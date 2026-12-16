"""Dedicated Hyperliquid spot agent for ``/tradespot``.

Spot metadata, balances, and orders are intentionally isolated from the
perpetual agent. Credential discovery and the Hyperliquid signing client are
reused from ``x_hyperliquid_agent``; this module never routes a spot request
through perpetual market discovery.
"""
from __future__ import annotations

from paths import (
    journal_path,
    safe_component,
    validate_local_path,
    atomic_write_text,
)

import hashlib
import json
import logging
import secrets
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from ..canonical import (
    CanonicalLadderResult,
    make_failure,
    make_success,
    sanitize_error_message,
)
from ..ladder_math import validate_ladder_child_math
from .x_hyperliquid_agent import _post_info

from decimal import ROUND_DOWN, ROUND_HALF_UP

from .x_hyperliquid_agent import _build_exchange_client, _lookup_credentials, _normalize_account_alias, _normalize_hyperliquid_order_price
from ..canonical import CanonicalBalance, CanonicalCancelGroupResult, CanonicalInstrument, CanonicalMarketPrice, CanonicalOrderGroup, CanonicalOrderResult, CanonicalResponse, normalize_balance

name = "hyperliquid"

_SPOT_META_CACHE: Optional[Dict[str, Any]] = None

# HyperCore token names are not always the display names used by the official
# frontend.  These are validated display aliases, not permanent market IDs;
# resolution still requires a matching live row in spotMeta.
_FRONTEND_ALIAS_BY_NATIVE = {
    "USOL": "SOL",
    "UBTC": "BTC",
    "UETH": "ETH",
    "UZEC": "ZEC",
}
_FRONTEND_ALIAS_BY_FULL_NAME = {
    "UNIT SOLANA": "SOL",
    "UNIT BITCOIN": "BTC",
    "UNIT ETHEREUM": "ETH",
    "UNIT ZCASH": "ZEC",
}


class SpotInstrumentError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def list_accounts() -> List[str]:
    """Return aliases with the shared Hyperliquid credential convention."""
    from .x_hyperliquid_agent import list_accounts as _list_accounts
    return _list_accounts()


def capabilities() -> List[str]:
    return [
        "balance", "orders", "open_orders", "list_instruments", "resolve_instrument",
        "market_price", "preview_order", "new_order", "cancel_orders", "order_history",
        "plan_ladder", "ladder", "ladder_reconcile", "ladder_list_unresolved",
    ]


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal("0")


def _text(value: Decimal) -> str:
    rendered = format(value.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered or "0"


def _step(decimals: Any) -> Decimal:
    try:
        n = int(decimals)
    except Exception:
        return Decimal("0")
    return Decimal("1").scaleb(-n) if n >= 0 else Decimal("0")


def _floor(value: Decimal, increment: Decimal) -> Decimal:
    if increment <= 0:
        return value
    return (value / increment).to_integral_value(rounding=ROUND_DOWN) * increment


def _parse_pair(value: Any) -> Tuple[str, str]:
    raw = str(value or "").strip().upper().replace("-", "/").replace(":", "/")
    if "/" not in raw:
        return "", ""
    base, quote = raw.split("/", 1)
    return base.strip(), quote.strip()


def _frontend_base(native_base: str, token: Mapping[str, Any]) -> str:
    full_name = str(token.get("fullName") or "").strip().upper()
    return _FRONTEND_ALIAS_BY_FULL_NAME.get(
        full_name, _FRONTEND_ALIAS_BY_NATIVE.get(native_base, native_base)
    )


def _native_pair(market: Mapping[str, Any]) -> str:
    return f"{market['base']}/{market['quote']}"


def _display_name(market: Mapping[str, Any]) -> str:
    return f"{market.get('display_base', market['base'])}/{market.get('display_quote', market['quote'])}"


def _parse_spot_meta(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    tokens = payload.get("tokens") if isinstance(payload, Mapping) else None
    universe = payload.get("universe") if isinstance(payload, Mapping) else None
    if not isinstance(tokens, list) or not isinstance(universe, list):
        raise SpotInstrumentError("SPOT_METADATA_INVALID", "Hyperliquid spot metadata is malformed.")
    token_by_index: Dict[int, Mapping[str, Any]] = {}
    for position, token in enumerate(tokens):
        if not isinstance(token, Mapping):
            continue
        try:
            token_by_index[int(token.get("index", position))] = token
        except (KeyError, TypeError, ValueError):
            continue
    rows: List[Dict[str, Any]] = []
    for fallback_index, item in enumerate(universe):
        if not isinstance(item, Mapping):
            continue
        raw_tokens = item.get("tokens")
        if not isinstance(raw_tokens, (list, tuple)) or len(raw_tokens) != 2:
            continue
        try:
            base_idx, quote_idx = int(raw_tokens[0]), int(raw_tokens[1])
            base_token, quote_token = token_by_index[base_idx], token_by_index[quote_idx]
        except (KeyError, TypeError, ValueError):
            continue
        if not isinstance(base_token, Mapping) or not isinstance(quote_token, Mapping):
            continue
        base, quote = str(base_token.get("name") or "").upper(), str(quote_token.get("name") or "").upper()
        if not base or not quote or base == quote:
            continue
        try:
            index = int(item.get("index", fallback_index))
        except (TypeError, ValueError):
            index = fallback_index
        sz_decimals = int(base_token.get("szDecimals", 0))
        price_decimals = max(0, 8 - sz_decimals)
        native_coin = str(item.get("name") or "").upper()
        if native_coin != "PURR/USDC":
            native_coin = f"@{index}"
        rows.append({
            "name": f"{base}/{quote}", "base": base, "quote": quote,
            "display_base": _frontend_base(base, base_token), "display_quote": quote,
            "base_token_index": base_idx, "quote_token_index": quote_idx,
            "universe_index": index, "asset_id": 10000 + index,
            "coin": native_coin, "is_canonical": bool(item.get("isCanonical")),
            "size_increment": _step(sz_decimals),
            "price_increment": _step(price_decimals),
            "minimum_size": _step(sz_decimals),
            # Hyperliquid documents MinTradeSpotNtl as 10 quote-token units.
            "minimum_notional": Decimal("10"),
            # Ladder-planner aliases. The exchange-agnostic planner reads
            # ``size_step``/``price_tick``/``min_notional``/``min_qty``
            # first and falls back to the increment names. Publishing both
            # keeps the ladder planner venue-neutral without teaching the
            # shared planner about Hyperliquid field names.
            "size_step": _step(sz_decimals),
            "price_tick": _step(price_decimals),
            "min_notional": Decimal("10"),
            "min_qty": _step(sz_decimals),
            "max_qty": Decimal("0"),
            "max_significant_figures": 5,
            "max_decimal_places": price_decimals,
            "allow_integer_prices": True,
            "allow_duplicate_prices": True,
            "price_rounding": "nearest",
        })
    if not rows:
        raise SpotInstrumentError("SPOT_MARKETS_EMPTY", "Hyperliquid published no usable spot markets.")
    return rows


def _resolve_market(symbol: str, markets: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    requested = str(symbol or "").strip().upper()
    if requested.startswith("@"):
        try:
            index = int(requested[1:])
        except ValueError as exc:
            raise SpotInstrumentError("INSTRUMENT_NOT_FOUND", "Invalid Hyperliquid spot market index.") from exc
        matches = [dict(row) for row in markets if int(row.get("universe_index", -1)) == index]
    else:
        base, quote = _parse_pair(requested)
        if not base and requested:
            matches = [
                dict(row) for row in markets
                if f"{row.get('base', '')}{row.get('quote', '')}" == requested
                or f"{row.get('display_base', row.get('base', ''))}{row.get('display_quote', row.get('quote', ''))}" == requested
            ]
            if not matches:
                matches = [
                    dict(row) for row in markets
                    if row.get("base") == requested or row.get("display_base", row.get("base")) == requested
                ]
        else:
            matches = [
                dict(row) for row in markets
                if (row.get("base") == base and row.get("quote") == quote)
                or (row.get("display_base", row.get("base")) == base and row.get("display_quote", row.get("quote")) == quote)
            ]
        canonical = [row for row in matches if row.get("is_canonical")]
        if len(canonical) == 1:
            matches = canonical
    if not matches:
        raise SpotInstrumentError("INSTRUMENT_NOT_FOUND", "Hyperliquid spot market not found.")
    if len(matches) != 1:
        raise SpotInstrumentError("INSTRUMENT_AMBIGUOUS", "Multiple Hyperliquid spot markets match this symbol.")
    return matches[0]


def _fetch_spot_meta() -> Mapping[str, Any]:
    global _SPOT_META_CACHE
    if _SPOT_META_CACHE is None:
        payload = _post_info({"type": "spotMeta"})
        if not isinstance(payload, Mapping):
            raise RuntimeError("Hyperliquid spotMeta returned an invalid response")
        _SPOT_META_CACHE = dict(payload)
    return _SPOT_META_CACHE


def _market(account: str, symbol: str) -> Dict[str, Any]:
    return _resolve_market(symbol, _parse_spot_meta(_fetch_spot_meta()))


def _fetch_spot_price(market: Mapping[str, Any]) -> Optional[str]:
    payload = _post_info({"type": "spotMetaAndAssetCtxs"})
    if not isinstance(payload, list) or len(payload) != 2:
        return None
    meta, contexts = payload
    universe = meta.get("universe") if isinstance(meta, Mapping) else None
    if not isinstance(universe, list) or not isinstance(contexts, list):
        return None
    target = int(market["universe_index"])
    context = next(
        (item for item in contexts if isinstance(item, Mapping) and str(item.get("coin") or "") == str(market["coin"])),
        None,
    )
    if context is None:
        for position, item in enumerate(universe):
            if not isinstance(item, Mapping) or int(item.get("index", -1)) != target:
                continue
            if position >= len(contexts) or not isinstance(contexts[position], Mapping):
                return None
            context = contexts[position]
            break
    if context is not None:
        for key in ("midPx", "markPx", "oraclePx"):
            value = context.get(key)
            if value is not None and str(value).strip():
                return _text(_dec(value))
    return None


def _market_price(account: str, symbol: str) -> CanonicalResponse:
    try:
        market = _market(account, symbol)
        price = _fetch_spot_price(market)
        if not price:
            return _error("market_price", account, "PRICE_UNAVAILABLE", "Hyperliquid returned no spot price.")
        instrument = _canonical_instrument(market, symbol)
        return make_success(
            "market_price", name, account,
            market_price=CanonicalMarketPrice(
                requested_symbol=symbol, market=str(market["coin"]),
                symbol=instrument.symbol, display_name=instrument.display_name,
                native_symbol=_native_pair(market), display_symbol=instrument.display_name,
                base=instrument.base, quote=instrument.quote, market_type="spot",
                price_increment=instrument.price_increment, size_increment=instrument.size_increment,
                minimum_size=instrument.minimum_size, minimum_notional=instrument.minimum_notional,
                mark_price=price, price=price, last_updated_time=str(__import__("time").time()),
            ),
            data={"price": price, "source": "hyperliquid_spot_meta_and_ctxs"},
        )
    except SpotInstrumentError as exc:
        return _error("market_price", account, exc.code, str(exc))
    except Exception as exc:
        return _error("market_price", account, "PRICE_UNAVAILABLE", str(exc))


def _preview_order(account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    side = str(request.get("side") or "").upper()
    quantity = str(request.get("quantity") or request.get("volume") or "")
    price = str(request.get("price") or request.get("limit_price") or "")
    try:
        market = _market(account, str(request.get("symbol") or ""))
        order = _build_order_request(market, side, quantity, price)
        wallet, _secret = _lookup_credentials(account)
        if not wallet:
            return _error("preview_order", account, "ACCOUNT_NOT_CONFIGURED", "Account is not configured.")
        balances = _fetch_spot_balances(wallet)
        required_coin = str(market["quote"] if side == "BUY" else market["base"])
        normalized_qty = _dec(order["sz"])
        normalized_price = _dec(order["limit_px"])
        required = normalized_qty * normalized_price if side == "BUY" else normalized_qty
        available = _available(balances, required_coin)
        if available < required:
            return _error("preview_order", account, "INSUFFICIENT_BALANCE", f"Insufficient {required_coin} balance.")
        return make_success(
            "preview_order", name, account,
            instrument=_canonical_instrument(market, str(request.get("symbol") or "")),
            data={
                "validation_status": "valid", "quantity": _text(normalized_qty),
                "limit_price": _text(normalized_price),
                "estimated_notional": _text(normalized_qty * normalized_price),
                "required_asset": required_coin, "required": _text(required),
                "available": _text(available), "minimum_notional": _text(_dec(market["minimum_notional"])),
            },
        )
    except SpotInstrumentError as exc:
        return _error("preview_order", account, exc.code, str(exc))
    except Exception as exc:
        return _error("preview_order", account, "PREVIEW_FAILED", str(exc))


def _fetch_spot_balances(wallet: str) -> List[Dict[str, Any]]:
    payload = _post_info({"type": "spotClearinghouseState", "user": wallet})
    rows = payload.get("balances") if isinstance(payload, Mapping) else None
    return [dict(row) for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []


def _available(rows: Sequence[Mapping[str, Any]], coin: str) -> Decimal:
    for row in rows:
        if str(row.get("coin") or row.get("token") or "").upper() == coin.upper():
            return max(Decimal("0"), _dec(row.get("total")) - _dec(row.get("hold")))
    return Decimal("0")


def _build_order_request(market: Mapping[str, Any], side: str, quantity: str, price: str) -> Dict[str, Any]:
    side_u = str(side).upper()
    if side_u not in {"BUY", "SELL"}:
        raise SpotInstrumentError("INVALID_SIDE", "Side must be BUY or SELL.")
    qty = _floor(_dec(quantity), _dec(market["size_increment"]))
    minimum_size = _dec(market.get("minimum_size"))
    minimum_notional = _dec(market.get("minimum_notional"))
    if qty <= 0 or (minimum_size > 0 and qty < minimum_size):
        raise SpotInstrumentError("INVALID_ORDER_PRECISION", "Quantity and price must remain positive after normalization.")
    px = _normalize_spot_price(_dec(price), _dec(market["size_increment"]))
    if px <= 0:
        raise SpotInstrumentError("INVALID_ORDER_PRECISION", "Quantity and price must remain positive after normalization.")
    if minimum_notional > 0 and qty * px < minimum_notional:
        raise SpotInstrumentError("MINIMUM_NOTIONAL", "Order value is below the Hyperliquid spot minimum notional.")
    return {
        "coin": str(market["coin"]), "is_buy": side_u == "BUY", "sz": float(qty),
        "limit_px": float(px), "order_type": {"limit": {"tif": "Gtc"}},
        "reduce_only": False,
    }


def _normalize_spot_price(price: Decimal, size_increment: Decimal) -> Decimal:
    """Return a price Hyperliquid will accept for a spot LIMIT order.

    Hyperliquid enforces two price rules for spot (MAX_DECIMALS = 8):
    at most ``8 - szDecimals`` decimal places, and at most 5 significant
    figures. A price with too many significant figures is REJECTED by the
    venue (tick error), not rounded for us, so it must be normalized before
    it reaches the wire. ``szDecimals`` is recovered from the size
    increment, which is derived from the same ``szDecimals`` field in
    ``spotMeta``.

    The shared perp helper implements exactly this rule and already accepts
    an ``is_spot`` flag, so spot and perpetual orders use one code path.
    """
    if price <= 0:
        raise SpotInstrumentError("INVALID_ORDER_PRECISION", "Price must be positive.")
    sz_decimals = 0
    if size_increment > 0:
        exponent = size_increment.normalize().as_tuple().exponent
        sz_decimals = max(0, -int(exponent))
    try:
        normalized = _normalize_hyperliquid_order_price(price, sz_decimals, is_spot=True)
    except Exception as exc:  # noqa: BLE001 - ValueError("INVALID_PRICE") and friends
        raise SpotInstrumentError(
            "INVALID_ORDER_PRECISION",
            "Price exceeds the Hyperliquid spot price precision limit.",
        ) from exc
    if normalized <= 0:
        raise SpotInstrumentError("INVALID_ORDER_PRECISION", "Price must be positive.")
    return normalized


def _canonical_instrument(market: Mapping[str, Any], requested: str) -> CanonicalInstrument:
    display_name = _display_name(market)
    return CanonicalInstrument(
        requested_symbol=requested, symbol=display_name,
        display_name=display_name, native_symbol=_native_pair(market),
        display_symbol=display_name, base=str(market.get("display_base", market["base"])),
        quote=str(market["quote"]), market_type="spot",
        price_increment=_text(_dec(market["price_increment"])),
        size_increment=_text(_dec(market["size_increment"])),
        minimum_size=_text(_dec(market["minimum_size"])),
        minimum_notional=_text(_dec(market["minimum_notional"])),
    )


def _error(operation: str, account: str, code: str, message: str) -> CanonicalResponse:
    return make_failure(operation, name, account, code, sanitize_error_message(message))


def _balance(account: str) -> CanonicalResponse:
    wallet, _secret = _lookup_credentials(account)
    if not wallet:
        return _error("balance", account, "ACCOUNT_NOT_CONFIGURED", "Account is not configured.")
    try:
        rows = _fetch_spot_balances(wallet)
        assets = []
        for row in rows:
            coin = str(row.get("coin") or row.get("token") or "").upper()
            total, hold = _dec(row.get("total")), _dec(row.get("hold"))
            if coin and total > 0:
                asset = {"asset": coin, "total": _text(total), "free": _text(total - hold), "locked": _text(hold)}
                # Some venues report balances under the native token name
                # while the instrument is presented under a display alias
                # (e.g. native USOL shown as SOL). Expose the alias so a
                # caller can match a display asset to its native balance
                # without hard-coding venue-specific names.
                display_asset = _FRONTEND_ALIAS_BY_NATIVE.get(coin)
                if display_asset:
                    asset["display_asset"] = display_asset
                assets.append(asset)
        usdc = next((_dec(row["total"]) for row in assets if row["asset"] == "USDC"), Decimal("0"))
        return make_success("balance", name, account, balance=normalize_balance(usdc, "USDC"), data={"assets": assets, "source": "hyperliquid_spot"})
    except Exception as exc:
        return _error("balance", account, "SPOT_BALANCE_FAILED", str(exc))


def _spot_native_coins() -> set[str]:
    return set(_spot_markets_by_coin())


def _spot_markets_by_coin() -> Dict[str, Dict[str, Any]]:
    return {str(row["coin"]): row for row in _parse_spot_meta(_fetch_spot_meta())}


def _normalize_order(row: Mapping[str, Any], market: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    side = "BUY" if str(row.get("side") or "").upper() in {"B", "BUY"} else "SELL"
    remaining = _dec(row.get("sz"))
    original = _dec(row.get("origSz")) if row.get("origSz") is not None else remaining
    executed = max(Decimal("0"), original - remaining)
    native_coin = str(row.get("coin") or "")
    display_symbol = _display_name(market) if market is not None else native_coin
    base_asset = str(market.get("display_base") or market.get("base") or "") if market is not None else ""
    quote_asset = str(market.get("display_quote") or market.get("quote") or "") if market is not None else ""
    return {
        "symbol": display_symbol, "pair": display_symbol, "display_symbol": display_symbol,
        "base_asset": base_asset, "quote_asset": quote_asset, "native_coin": native_coin,
        "quantity_unit": base_asset, "price_unit": quote_asset, "side": side,
        "type": "LIMIT", "price": _text(_dec(row.get("limitPx") or row.get("px"))),
        "orig_qty": _text(original),
        "executed_qty": _text(executed),
        "remaining_qty": _text(remaining),
        "status": str(row.get("status") or "NEW"), "order_id": str(row.get("oid") or ""),
    }


def _fetch_orders(wallet: str, history: bool = False) -> List[Dict[str, Any]]:
    kind = "historicalOrders" if history else "openOrders"
    payload = _post_info({"type": kind, "user": wallet})
    raw_rows = payload if isinstance(payload, list) else payload.get("orders", []) if isinstance(payload, Mapping) else []
    markets_by_coin = _spot_markets_by_coin()
    rows: List[Dict[str, Any]] = []
    if history:
        # Hyperliquid returns one record per status transition, so a single
        # order can appear several times with conflicting statuses (the
        # original "open" placement record plus a later "canceled"/"filled"
        # transition). Keep only the newest record per oid, otherwise the
        # same order is reported twice with contradictory state.
        latest: Dict[str, Dict[str, Any]] = {}
        for raw in raw_rows:
            if not isinstance(raw, Mapping):
                continue
            row = dict(raw.get("order") or raw)
            if raw.get("status") is not None:
                row["status"] = raw.get("status")
            oid = str(row.get("oid") or "")
            if not oid:
                continue
            timestamp = raw.get("statusTimestamp")
            try:
                ts = int(timestamp)
            except (TypeError, ValueError):
                ts = 0
            previous = latest.get(oid)
            if previous is None or ts >= int(previous.get("_status_ts", -1)):
                row["_status_ts"] = ts
                latest[oid] = row
        candidates = list(latest.values())
    else:
        candidates = [dict(raw) for raw in raw_rows if isinstance(raw, Mapping)]
    for row in candidates:
        row.pop("_status_ts", None)
        market = markets_by_coin.get(str(row.get("coin") or ""))
        if market is not None:
            rows.append(_normalize_order(row, market))
    return rows


def _orders(account: str, history: bool = False, operation: str = "") -> CanonicalResponse:
    wallet, _secret = _lookup_credentials(account)
    operation = operation or ("order_history" if history else "orders")
    if not wallet:
        return _error(operation, account, "ACCOUNT_NOT_CONFIGURED", "Account is not configured.")
    try:
        rows = _fetch_orders(wallet, history)
        groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for row in rows:
            groups.setdefault((row["display_symbol"], row["side"]), []).append(row)
        order_groups = []
        for (symbol, side), items in groups.items():
            qty = sum((_dec(item["remaining_qty"]) for item in items), Decimal("0"))
            notional = sum((_dec(item["price"]) * _dec(item["remaining_qty"]) for item in items), Decimal("0"))
            order_groups.append(CanonicalOrderGroup(symbol=symbol, side=side, order_count=len(items), total_size=_text(qty), vwap=_text(notional / qty) if qty else "", min_price=_text(min(_dec(item["price"]) for item in items)), max_price=_text(max(_dec(item["price"]) for item in items)), display_type="LIMIT"))
        return make_success(operation, name, account, open_order_count=len(rows) if not history else None, order_groups=order_groups if not history else None, data={"orders": rows, "source": "hyperliquid_spot"})
    except Exception as exc:
        return _error(operation, account, "SPOT_ORDERS_FAILED", str(exc))


def _new_order(account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    wallet, _secret = _lookup_credentials(account)
    if not wallet:
        return _error("new_order", account, "ACCOUNT_NOT_CONFIGURED", "Account is not configured.")
    side = str(request.get("side") or "").upper()
    quantity, price = str(request.get("quantity") or request.get("volume") or ""), str(request.get("price") or "")
    try:
        market = _market(account, str(request.get("symbol") or ""))
        order = _build_order_request(market, side, quantity, price)
        balances = _fetch_spot_balances(wallet)
        required_coin = str(market["quote"] if side == "BUY" else market["base"])
        required = _dec(order["sz"]) * _dec(order["limit_px"]) if side == "BUY" else _dec(order["sz"])
        if _available(balances, required_coin) < required:
            return _error("new_order", account, "INSUFFICIENT_BALANCE", f"Insufficient {required_coin} balance.")
        client, _wallet, _secret = _build_exchange_client(account)
        if client is None:
            return _error("new_order", account, "ACCOUNT_NOT_CONFIGURED", "Account signing client is unavailable.")
        response = client.bulk_orders([order])
        statuses = (((response or {}).get("response") or {}).get("data") or {}).get("statuses", [])
        status = statuses[0] if statuses else {}
        if not isinstance(status, Mapping) or not (status.get("resting") or status.get("filled")):
            return _error("new_order", account, "ORDER_REJECTED", "Hyperliquid rejected the spot order.")
        state = status.get("resting") or status.get("filled") or {}
        oid = state.get("oid")
        submitted_qty, submitted_px = _text(_dec(order["sz"])), _text(_dec(order["limit_px"]))
        return make_success("new_order", name, account, order=CanonicalOrderResult(symbol=str(market["name"]), side=side, order_type="LIMIT", requested_volume=quantity, requested_price=price, submitted_volume=submitted_qty, submitted_price=submitted_px, verified=True, status="filled" if status.get("filled") else "resting", exchange_order_id=oid), data={"asset_id": market["asset_id"], "coin": market["coin"]})
    except SpotInstrumentError as exc:
        return _error("new_order", account, exc.code, str(exc))
    except Exception as exc:
        return _error("new_order", account, "ORDER_SUBMISSION_FAILED", str(exc))


def _cancel_orders(account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    wallet, _secret = _lookup_credentials(account)
    if not wallet:
        return _error("cancel_orders", account, "ACCOUNT_NOT_CONFIGURED", "Account is not configured.")
    try:
        market = _market(account, str(request.get("symbol") or ""))
        wanted = {int(value) for value in request.get("order_ids", [])}
        orders = [
            row for row in _fetch_orders(wallet)
            if (not wanted or int(row["order_id"]) in wanted)
            and str(row.get("native_coin") or row.get("symbol")) == market["coin"]
            and row["side"].lower() == str(request.get("side") or "").lower()
        ]
        if not orders:
            return _error("cancel_orders", account, "NO_TARGET_ORDERS", "No matching spot orders were found.")
        client, _wallet, _secret = _build_exchange_client(account)
        if client is None:
            return _error("cancel_orders", account, "ACCOUNT_NOT_CONFIGURED", "Account signing client is unavailable.")
        requests = [{"coin": market["coin"], "oid": int(row["order_id"])} for row in orders]
        response = client.bulk_cancel(requests)
        statuses = (((response or {}).get("response") or {}).get("data") or {}).get("statuses", [])
        cancelled = sum(1 for item in statuses if item == "success")
        verified = len(statuses) == len(requests) and cancelled == len(requests)
        result = CanonicalCancelGroupResult(symbol=_display_name(market), side=str(request.get("side") or "").lower(), targeted_order_count=len(requests), cancelled_order_count=cancelled, confirmed_absent_count=cancelled, remaining_target_count=len(requests) - cancelled, verified=verified, partial=not verified, status="success" if verified else "partial")
        return make_success("cancel_orders", name, account, cancel_group=result, data={"cancelled": cancelled, "remaining": len(requests) - cancelled}) if verified else make_failure("cancel_orders", name, account, "CANCEL_STATUS_UNKNOWN", "Cancellation could not be fully verified.", cancel_group=result, data={"cancelled": cancelled, "remaining": len(requests) - cancelled})
    except SpotInstrumentError as exc:
        return _error("cancel_orders", account, exc.code, str(exc))
    except Exception as exc:
        return _error("cancel_orders", account, "CANCEL_STATUS_UNKNOWN", str(exc))


def execute(request: Dict[str, Any]) -> CanonicalResponse:
    if not isinstance(request, dict):
        return _error("", "", "INVALID_REQUEST", "Request must be a dict.")
    operation, account = str(request.get("operation") or ""), str(request.get("account") or "").strip().upper()
    if not operation:
        return _error("", account, "INVALID_REQUEST", "Missing operation.")
    if not account:
        return _error(operation, account, "MISSING_ACCOUNT", "Account alias is required.")
    if operation == "balance":
        return _balance(account)
    if operation in {"orders", "open_orders"}:
        return _orders(account, False, operation)
    if operation == "order_history":
        return _orders(account, True, operation)
    if operation == "list_instruments":
        try:
            rows = _parse_spot_meta(_fetch_spot_meta())
            query = str(request.get("query") or "").upper()
            items = [
                dict(row) for row in rows
                if not query
                or query in row["name"]
                or query in row["base"]
                or query in f"{row['base']}{row['quote']}"
                or query in _display_name(row)
                or query in f"{row.get('display_base', row['base'])}{row.get('display_quote', row['quote'])}"
            ]
            instruments = []
            for row in items:
                instruments.append({
                    **row,
                    "symbol": f"{row.get('display_base', row['base'])}{row.get('display_quote', row['quote'])}",
                    "baseAsset": row.get("display_base", row["base"]), "quoteAsset": row["quote"],
                    "display_name": _display_name(row), "native_symbol": row["name"],
                    "native_coin": row["coin"], "status": "TRADING",
                    "isSpotTradingAllowed": True, "api_eligible": True,
                    "size_increment": _text(row["size_increment"]),
                    "price_increment": _text(row["price_increment"]),
                    "minimum_size": _text(row["minimum_size"]),
                    # Ladder-planner aliases (see _parse_spot_meta).
                    "size_step": _text(row["size_step"]),
                    "price_tick": _text(row["price_tick"]),
                    "min_notional": _text(row["min_notional"]),
                    "min_qty": _text(row["min_qty"]),
                    "max_qty": _text(row["max_qty"]),
                    "minimum_notional": _text(row["minimum_notional"]),
                })
            return make_success(operation, name, account, data={"instruments": instruments, "count": len(instruments)})
        except Exception as exc:
            return _error(operation, account, "SPOT_MARKETS_FAILED", str(exc))
    if operation == "resolve_instrument":
        try:
            requested = str(request.get("symbol") or "")
            market = _market(account, requested)
            instrument = _canonical_instrument(market, requested)
            return make_success(operation, name, account, instrument=instrument, data={
                "asset_id": market["asset_id"], "coin": market["coin"],
                "base": market["base"], "quote": market["quote"],
                "native_symbol": _native_pair(market), "display_symbol": instrument.display_symbol,
                "base_token": market["base"], "quote_token": market["quote"],
                # Ladder-planner aliases (see _parse_spot_meta). The wizard
                # re-resolves the instrument at confirmation time and
                # requires ``size_step`` to be present before it will
                # submit anything.
                "size_step": _text(market["size_step"]),
                "price_tick": _text(market["price_tick"]),
                "min_notional": _text(market["min_notional"]),
                "min_qty": _text(market["min_qty"]),
                "max_qty": _text(market["max_qty"]),
                "max_significant_figures": market["max_significant_figures"],
                "max_decimal_places": market["max_decimal_places"],
                "allow_integer_prices": market["allow_integer_prices"],
                "allow_duplicate_prices": market["allow_duplicate_prices"],
                "price_rounding": market["price_rounding"],
                "size_increment": _text(market["size_increment"]),
                "price_increment": _text(market["price_increment"]),
                "minimum_size": _text(market["minimum_size"]),
                "minimum_notional": _text(market["minimum_notional"]),
            })
        except SpotInstrumentError as exc:
            return _error(operation, account, exc.code, str(exc))
        except Exception as exc:
            return _error(operation, account, "SPOT_MARKETS_FAILED", str(exc))
    if operation == "new_order":
        return _new_order(account, request)
    if operation == "market_price":
        return _market_price(account, str(request.get("symbol") or ""))
    if operation == "preview_order":
        return _preview_order(account, request)
    if operation == "cancel_orders":
        return _cancel_orders(account, request)
    if operation in {"plan_ladder", "ladder", "ladder_reconcile", "ladder_list_unresolved"}:
        if operation == "plan_ladder":
            return plan_ladder(request)
        if operation == "ladder":
            return _ladder(account, request)
        if operation == "ladder_reconcile":
            return _execute_reconcile_batch(account, request)
        return _execute_list_unresolved(account)
    return _error(operation, account, "NOT_IMPLEMENTED", "Unsupported Hyperliquid spot operation.")


__all__ = ["name", "list_accounts", "capabilities", "execute", "SpotInstrumentError", "_parse_spot_meta", "_resolve_market", "_build_order_request"]

# ------------------------------------------------------------------------
# Spot ladder execution and reconciliation
# ------------------------------------------------------------------------

logger = logging.getLogger(__name__)

# Hyperliquid caps a single ``bulk_orders`` action. We keep batches small
# so a partial failure cannot silently swallow a large plan, and so the
# per-batch result mapping stays unambiguous.
HL_SPOT_LADDER_BATCH_MAX = 20

# Durable execution record naming. The directory is exchange-qualified so
# a MEXC execution and a Hyperliquid execution can never collide even when
# they use the same execution id.
_HL_SPOT_LADDER_DIRNAME = "hyperliquid-spot"

_LADDER_EXEC_ID_HEX_LEN = 16
_LADDER_INDEX_DEC_LEN = 4

# Hyperliquid client order ids are a 16-byte hex string ("0x" + 32 hex
# chars). We derive them deterministically from the execution id + child
# index so a restart can rebuild the identical id set and reconcile
# against the venue by cloid.
_CLOID_PREFIX = "0x"

_RECONCILE_CLASSIFICATIONS = (
    "FOUND_OPEN",
    "FOUND_FILLED",
    "FOUND_CANCELED",
    "FOUND_OTHER_TERMINAL",
    "NOT_FOUND",
    "QUERY_UNKNOWN",
)


# --------------------------------------------------------------------------
# Durable record storage
# --------------------------------------------------------------------------

def _ladder_record_dir(account: str) -> Path:
    """Return the validated account journal directory."""
    safe_component(account)
    return journal_path("hyperliquid_spot", account)



def _ladder_record_path(
    account: str, execution_id: str
) -> Path:
    """Return the validated execution journal path."""
    safe_component(execution_id)
    return validate_local_path(
        _ladder_record_dir(account)
        / f"{execution_id}.json"
    )


def _json_safe(value: Any) -> Any:
    """Return ``value`` as JSON-serializable primitives."""
    if isinstance(value, Decimal):
        return _text(value)
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value



def _ladder_persist_atomic(
    path: Path, payload: Dict[str, Any]
) -> None:
    """Persist a private journal atomically; propagate failures."""
    atomic_write_text(
        path,
        json.dumps(_json_safe(payload), sort_keys=True, indent=2),
    )


def _ladder_load_record(account: str, execution_id: str) -> Optional[Dict[str, Any]]:
    """Load the durable record for ``account/execution_id`` (None if absent)."""
    path = _ladder_record_path(account, execution_id)
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            record = json.load(handle)
    except Exception:  # noqa: BLE001
        return None
    return record if isinstance(record, dict) else None


def _ladder_new_execution_id() -> str:
    """Return a fresh unique execution id."""
    return secrets.token_hex(_LADDER_EXEC_ID_HEX_LEN // 2)[:_LADDER_EXEC_ID_HEX_LEN]


def _ladder_new_client_order_id(execution_id: str, child_index: int) -> str:
    """Return a deterministic Hyperliquid-valid client order id (cloid).

    Hyperliquid requires ``0x`` followed by exactly 32 hex characters. We
    derive the value from the execution id and the child index so the same
    execution always produces the same cloid set, which is what makes
    read-only reconciliation by cloid possible after a restart.
    """
    if not (isinstance(execution_id, str) and len(execution_id) == _LADDER_EXEC_ID_HEX_LEN):
        raise ValueError(f"execution_id must be {_LADDER_EXEC_ID_HEX_LEN} hex chars")
    seed = f"{execution_id}:{int(child_index):0{_LADDER_INDEX_DEC_LEN}d}"
    # Deterministic derivation keeps the cloid stable across restarts
    # without reusing the execution id verbatim.
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return _CLOID_PREFIX + digest[:32]


def _cloid_from_client_order_id(client_order_id: str) -> Optional[Any]:
    """Return an SDK ``Cloid`` for ``client_order_id`` (None if invalid)."""
    raw = str(client_order_id or "").strip()
    if not raw.startswith(_CLOID_PREFIX) or len(raw) != 34:
        return None
    try:
        from hyperliquid.utils.types import Cloid

        return Cloid(raw)
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------
def plan_ladder(request: Mapping[str, Any]) -> Any:
    """Validate and plan a Hyperliquid Spot ladder without placing orders."""
    from ..ladder_math import compute_ladder_with_min_notional, plan_as_dict

    account = str(request.get("account") or "")
    try:
        instrument = request.get("instrument")
        if not isinstance(instrument, Mapping):
            raise ValueError("MISSING_INSTRUMENT")
        total_volume_raw = request.get("total_volume")
        budget_raw = request.get("total_quote_budget")
        total_volume = Decimal(str(total_volume_raw)) if total_volume_raw is not None else None
        budget = Decimal(str(budget_raw)) if budget_raw is not None else None
        plan = compute_ladder_with_min_notional(
            side=str(request.get("side") or ""),
            distribution=str(request.get("distribution") or ""),
            start_price=Decimal(str(request.get("start_price"))),
            end_price=Decimal(str(request.get("end_price"))),
            order_count=int(request.get("order_count") or 0),
            instrument=instrument,
            # Hyperliquid documents MinTradeSpotNtl as 10 quote-token units.
            min_notional=Decimal(str(instrument.get("min_notional") or instrument.get("minimum_notional") or 0)),
            total_volume=total_volume,
            total_quote_budget=budget,
        )
    except (InvalidOperation, TypeError, ValueError) as exc:
        return make_failure(
            operation="plan_ladder",
            exchange=name,
            account=account,
            code="INVALID_LADDER_PLAN",
            message=sanitize_error_message(str(exc)),
        )
    return make_success(
        operation="plan_ladder",
        exchange=name,
        account=account,
        data={"plan": plan_as_dict(plan)},
    )


# --------------------------------------------------------------------------
# Child validation
# --------------------------------------------------------------------------
def _ladder_validate_child(
    child: Mapping[str, Any],
    *,
    expected_symbol: Optional[str] = None,
    expected_side: Optional[str] = None,
    instrument: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Return an error code for an invalid child, or None when valid."""
    if not isinstance(child, Mapping):
        return "CHILD_NOT_MAPPING"
    required = ("symbol", "side", "quantity", "price", "client_order_id")
    for key in required:
        if not str(child.get(key) or "").strip():
            return f"MISSING_{key.upper()}"
    symbol = str(child.get("symbol") or "").strip().upper().replace("/", "")
    if expected_symbol and symbol != expected_symbol:
        return "MIXED_SYMBOLS"
    side = str(child.get("side") or "").strip().upper()
    if expected_side and side != expected_side:
        return "MIXED_SIDES"
    if side not in {"BUY", "SELL"}:
        return "INVALID_SIDE"
    order_type = str(child.get("type") or child.get("order_type") or "LIMIT").strip().upper()
    if order_type != "LIMIT":
        return "MARKET_NOT_ALLOWED"
    constraints = instrument or {}

    return validate_ladder_child_math(
        price=child.get("price"),
        quantity=child.get("quantity"),
        price_increment=constraints.get(
            "price_tick",
            constraints.get("price_increment", 0),
        ),
        size_increment=constraints.get(
            "size_step",
            constraints.get("size_increment", 0),
        ),
        min_qty=constraints.get(
            "min_qty",
            constraints.get("minimum_size", 0),
        ),
        max_qty=constraints.get("max_qty", 0),
        min_notional=constraints.get(
            "min_notional",
            constraints.get("minimum_notional", 0),
        ),
        max_significant_figures=constraints.get(
            "max_significant_figures"
        ),
        max_decimal_places=constraints.get(
            "max_decimal_places"
        ),
        allow_integer_prices=constraints.get(
            "allow_integer_prices", True
        ),
    )


def _ladder_plan_batches(children: List[Mapping[str, Any]]) -> List[List[Mapping[str, Any]]]:
    """Split children into deterministic <=N-child batches, oldest-first."""
    if not children:
        return []
    return [
        list(children[i : i + HL_SPOT_LADDER_BATCH_MAX])
        for i in range(0, len(children), HL_SPOT_LADDER_BATCH_MAX)
    ]


def _ladder_child_status(child_result: Any) -> str:
    """Classify one bulk_orders child result as ACCEPTED/REJECTED/UNKNOWN."""
    if not isinstance(child_result, Mapping):
        return "UNKNOWN"
    resting = child_result.get("resting")
    filled = child_result.get("filled")
    if isinstance(resting, Mapping) or isinstance(filled, Mapping):
        return "ACCEPTED"
    error = child_result.get("error")
    if error is not None:
        return "REJECTED"
    return "UNKNOWN"


def _vwap(children: Sequence[Mapping[str, Any]], qty_key: str, price_key: str) -> Optional[Decimal]:
    """Decimal VWAP across accepted children. None if no accepted quantity."""
    total_qty = Decimal("0")
    total_notional = Decimal("0")
    for child in children:
        try:
            quantity = Decimal(str(child.get(qty_key) or "0"))
            price = Decimal(str(child.get(price_key) or "0"))
        except Exception:  # noqa: BLE001
            continue
        if quantity <= 0 or price <= 0:
            continue
        total_qty += quantity
        total_notional += quantity * price
    if total_qty <= 0:
        return None
    return total_notional / total_qty


# --------------------------------------------------------------------------
# Submission
# --------------------------------------------------------------------------
def _submit_batch(client: Any, batch: List[Mapping[str, Any]], market: Mapping[str, Any]) -> Dict[str, Any]:
    """Submit one batch of LIMIT spot orders. Returns a classified outcome.

    Outcome kinds:
      OK              - the venue answered with a per-child status list
      HTTP_REJECTED   - the venue rejected the action (4xx)
      AMBIGUOUS_ERROR - the venue answered 5xx / timed out / malformed;
                        the request MAY have been processed, so the caller
                        must treat it as UNKNOWN and stop.
    """
    orders: List[Dict[str, Any]] = []
    for child in batch:
        coin = str(market["coin"])
        side_u = str(child.get("side") or "").upper()
        quantity = _dec(child.get("quantity"))
        price = _dec(child.get("price"))
        cloid = _cloid_from_client_order_id(str(child.get("client_order_id") or ""))
        order: Dict[str, Any] = {
            "coin": coin,
            "is_buy": side_u == "BUY",
            "sz": float(quantity),
            "limit_px": float(price),
            "order_type": {"limit": {"tif": "Gtc"}},
            "reduce_only": False,
        }
        if cloid is not None:
            order["cloid"] = cloid
        orders.append(order)

    try:
        response = client.bulk_orders(orders)
    except Exception as exc:  # noqa: BLE001 - transport failure is uncertain
        return {
            "kind": "AMBIGUOUS_ERROR",
            "error_code": "TRANSPORT_ERROR",
            "message": sanitize_error_message(str(exc)),
            "statuses": None,
            "http_status": None,
        }

    statuses = (((response or {}).get("response") or {}).get("data") or {}).get("statuses")
    if not isinstance(statuses, list):
        return {
            "kind": "AMBIGUOUS_ERROR",
            "error_code": "MALFORMED_RESPONSE",
            "message": "Hyperliquid returned no per-child status list.",
            "statuses": None,
            "http_status": None,
        }
    return {
        "kind": "OK",
        "error_code": None,
        "message": None,
        "statuses": statuses,
        "http_status": None,
    }


def _ladder(account: str, request: Mapping[str, Any]) -> Any:
    """Submit a Hyperliquid Spot ladder."""
    from plugins.trade.ladder_progress import emit_progress
    wallet, _secret = _lookup_credentials(account)
    if not wallet:
        return _error("ladder", account, "ACCOUNT_NOT_CONFIGURED", "Account is not configured.")

    children_in = request.get("children")
    if not isinstance(children_in, list) or not children_in:
        return _error("ladder", account, "MISSING_CHILDREN", "Ladder request must contain a non-empty list of FINAL precomputed children.")
    if len(children_in) > 500:
        return _error("ladder", account, "LADDER_TOO_LARGE", f"Ladder of {len(children_in)} children exceeds the 500-child safety cap.")

    if any(not isinstance(child, Mapping) for child in children_in):
        return _error(
            "ladder", account, "CHILD_NOT_MAPPING",
            "Every ladder child must be a mapping.",
        )

    expected_symbol = str(children_in[0].get("symbol") or "").strip().upper().replace("/", "")
    expected_side = str(children_in[0].get("side") or "").strip().upper()

    symbol = str(children_in[0].get("symbol") or "").strip().upper().replace("/", "")
    side = str(children_in[0].get("side") or "").strip().upper()

    # Resolve the NATIVE spot asset. The ladder always trades the spot
    # universe entry (e.g. ``@107``); never a perpetual coin of the same
    # ticker.
    try:
        market = _market(account, str(children_in[0].get("symbol") or ""))
    except Exception as exc:  # noqa: BLE001
        return _error("ladder", account, "INSTRUMENT_NOT_FOUND", sanitize_error_message(str(exc)))

    # Preserve final prices and quantities from the shared planner.
    normalized_children = [dict(child) for child in children_in]

    # Validate EVERY child BEFORE any network write.
    for idx, child in enumerate(normalized_children):
        err = _ladder_validate_child(
            child,
            expected_symbol=expected_symbol,
            expected_side=expected_side,
            instrument=market,
        )
        if err == "MARKET_NOT_ALLOWED":
            return _error("ladder", account, "LIMIT_ONLY", f"Child {idx}: MARKET orders are not supported by /tradespot ladder. Use LIMIT only.")
        if err:
            return _error("ladder", account, err, f"Child {idx}: {err.replace('_', ' ').lower()}.")

    # Re-read the exact selected account immediately before any write.
    try:
        balances = _fetch_spot_balances(wallet)
    except Exception as exc:  # noqa: BLE001
        return _error("ladder", account, "BALANCE_UNAVAILABLE", sanitize_error_message(str(exc)))

    base_asset = str(market.get("base") or "").upper()
    quote_asset = str(market.get("quote") or "").upper()
    if not base_asset or not quote_asset:
        return _error("ladder", account, "INSTRUMENT_METADATA_REQUIRED", "Hyperliquid Spot ladder requires base and quote metadata for balance validation.")

    required = sum(
        (
            _dec(child.get("quantity")) * _dec(child.get("price"))
            if side == "BUY"
            else _dec(child.get("quantity"))
            for child in children_in
        ),
        Decimal("0"),
    )
    required_asset = quote_asset if side == "BUY" else base_asset
    available = _available(balances, required_asset)
    if available < required:
        return _error(
            "ladder",
            account,
            "INSUFFICIENT_BALANCE",
            f"Insufficient free {required_asset} for ladder: need {_text(required)}, have {_text(available)}.",
        )

    requested_order_count = len(normalized_children)
    requested_volume = sum((_dec(child.get("quantity")) for child in normalized_children), Decimal("0"))

    # PERSIST BEFORE THE FIRST WRITE.
    upstream_execution_id = str(request.get("execution_id") or "").strip()
    if upstream_execution_id and len(upstream_execution_id) == _LADDER_EXEC_ID_HEX_LEN:
        execution_id = upstream_execution_id
    else:
        execution_id = _ladder_new_execution_id()

    prepared_children: List[Dict[str, Any]] = []
    for idx, child in enumerate(normalized_children):
        prepared = dict(child)
        prepared["client_order_id"] = _ladder_new_client_order_id(execution_id, idx)
        prepared_children.append(prepared)

    durable_record: Dict[str, Any] = {
        "version": 1,
        "execution_id": execution_id,
        "exchange": "hyperliquid",
        "account": account,
        "instrument": symbol,
        "exchange_symbol": symbol,
        "native_coin": str(market["coin"]),
        "asset_id": market["asset_id"],
        "side": side,
        "distribution": str(request.get("distribution") or ""),
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
        "submission_state": "PREPARED",
        "planned_vwap": _text(_vwap(
            [{"quantity": c.get("quantity"), "price": c.get("price")} for c in normalized_children],
            "quantity", "price",
        ) or Decimal("0")),
        "children": [
            {
                "index": idx,
                "client_order_id": c["client_order_id"],
                "exchange_order_id": None,
                "quantity": str(c.get("quantity") or ""),
                "price": str(c.get("price") or ""),
                "submission_classification": "NOT_ATTEMPTED",
                "reconciliation_classification": None,
                "batch_index": None,
            }
            for idx, c in enumerate(prepared_children)
        ],
        "last_reconciliation_at": None,
        "last_reconciliation_error": None,
    }
    try:
        _ladder_persist_atomic(_ladder_record_path(account, execution_id), durable_record)
    except Exception as exc:  # noqa: BLE001
        # FAIL CLOSED. The durable record is what makes a submitted
        # ladder reconcilable by cloid. If it cannot be written, orders
        # placed afterwards would have no durable trace, so the ladder
        # must NOT send them. Stop before the first network write.
        logger.error(
            "ladder_persist_pre_failed account=%s execution_id=%s err=%s",
            account, execution_id, sanitize_error_message(str(exc)),
        )
        return _error(
            "ladder", account, "DURABLE_RECORD_WRITE_FAILED",
            "The durable ladder record could not be written, so no orders "
            "were sent. A submitted ladder must be reconcilable.",
        )

    client, _wallet, _secret = _build_exchange_client(account)
    if client is None:
        return _error("ladder", account, "ACCOUNT_NOT_CONFIGURED", "Account signing client is unavailable.")

    batches = _ladder_plan_batches(prepared_children)
    batch_records: List[Dict[str, Any]] = []
    accepted_qty = Decimal("0")
    accepted_notional = Decimal("0")
    accepted_order_ids: List[str] = []
    accepted_count = 0
    rejected_count = 0
    unknown_count = 0
    stopped_early = False
    exchange_reason: Optional[str] = None

    for batch_index, batch in enumerate(batches):
        outcome = _submit_batch(client, batch, market)
        record: Dict[str, Any] = {
            "batch_index": batch_index,
            "children_attempted": [str(c.get("client_order_id") or "") for c in batch],
            "planned_vwap": _text(_vwap(
                [{"quantity": c.get("quantity"), "price": c.get("price")} for c in batch],
                "quantity", "price",
            ) or Decimal("0")),
            "request": {
                "endpoint": "/exchange",
                "method": "POST",
                "action": "order",
                "order_count": len(batch),
                "native_coin": str(market["coin"]),
                "asset_id": market["asset_id"],
                "first_2_order_objects": [
                    {
                        "coin": str(market["coin"]),
                        "is_buy": str(c.get("side")).upper() == "BUY",
                        "sz": str(c.get("quantity")),
                        "limit_px": str(c.get("price")),
                        "order_type": {"limit": {"tif": "Gtc"}},
                        "client_order_id": str(c.get("client_order_id")),
                    }
                    for c in batch[:2]
                ],
            },
            "response": {"kind": outcome["kind"]},
        }

        if outcome["kind"] != "OK":
            # Ambiguous outcome: the request may have reached the venue.
            # Mark the whole batch UNKNOWN and STOP. Never retry.
            record["status"] = "UNKNOWN"
            record["error_code"] = outcome["error_code"]
            record["exchange_reason"] = outcome["message"]
            record["child_results"] = [
                {
                    "client_order_id": str(c.get("client_order_id") or ""),
                    "status": "UNKNOWN",
                    "quantity": str(c.get("quantity") or ""),
                    "price": str(c.get("price") or ""),
                    "message": outcome["message"] or outcome["kind"],
                }
                for c in batch
            ]
            unknown_count += len(batch)
            stopped_early = True
            exchange_reason = outcome["message"] or outcome["kind"]
            batch_records.append(record)
            break

        statuses = outcome["statuses"]
        record["child_results"] = []
        record["exchange_order_ids"] = []
        accepted_qty_batch = Decimal("0")
        accepted_notional_batch = Decimal("0")
        for child_in, child_result in zip(batch, statuses):
            status = _ladder_child_status(child_result)
            child_record: Dict[str, Any] = {
                "client_order_id": str(child_in.get("client_order_id") or ""),
                "status": status,
                "quantity": str(child_in.get("quantity") or ""),
                "price": str(child_in.get("price") or ""),
            }
            if isinstance(child_result, Mapping):
                state = child_result.get("resting") or child_result.get("filled") or {}
                if isinstance(state, Mapping) and state.get("oid") is not None:
                    child_record["exchange_order_id"] = str(state.get("oid"))
                error = child_result.get("error")
                if error is not None:
                    child_record["error"] = sanitize_error_message(str(error))
                    child_record["message"] = sanitize_error_message(str(error))
            record["child_results"].append(child_record)
            if status == "ACCEPTED":
                accepted_count += 1
                quantity = _dec(child_in.get("quantity"))
                price = _dec(child_in.get("price"))
                accepted_qty_batch += quantity
                accepted_notional_batch += quantity * price
                state = child_result.get("resting") or child_result.get("filled") or {}
                oid = state.get("oid") if isinstance(state, Mapping) else None
                if oid is not None:
                    record["exchange_order_ids"].append(str(oid))
                    accepted_order_ids.append(str(oid))
            elif status == "REJECTED":
                rejected_count += 1
                if not exchange_reason:
                    exchange_reason = str(child_record.get("message") or "Hyperliquid rejected a child order.")
            else:
                unknown_count += 1

        # Children the venue did not describe at all are UNKNOWN.
        for child_in in batch[len(statuses) :]:
            record["child_results"].append({
                "client_order_id": str(child_in.get("client_order_id") or ""),
                "status": "UNKNOWN",
                "quantity": str(child_in.get("quantity") or ""),
                "price": str(child_in.get("price") or ""),
                "message": "Hyperliquid returned no per-child result.",
            })
            unknown_count += 1

        record["status"] = "ACCEPTED" if (rejected_count + unknown_count == 0) else "PARTIAL"
        record["accepted_vwap"] = (
            _text(accepted_notional_batch / accepted_qty_batch) if accepted_qty_batch > 0 else None
        )
        batch_records.append(record)
        accepted_qty += accepted_qty_batch
        try:
            emit_progress(
                request.get("on_progress"),
                status="submitting",
                placed=accepted_count,
                total=requested_order_count,
                confirmed_volume=str(accepted_qty),
            )
        except Exception:
            # Progress is observational only.
            pass
        accepted_notional += accepted_notional_batch

        if rejected_count or unknown_count:
            # A rejected/uncertain child stops the ladder: continuing would
            # place orders the user did not intend to place.
            stopped_early = True
            break

    attempted_total = sum(len(r["children_attempted"]) for r in batch_records)
    not_attempted_count = requested_order_count - attempted_total

    # PERSIST AFTER ALL BATCHES.
    try:
        cid_class: Dict[str, str] = {}
        for rec in batch_records:
            for child_res in rec.get("child_results", []) or []:
                if not isinstance(child_res, Mapping):
                    continue
                cid = str(child_res.get("client_order_id") or "")
                if cid:
                    cid_class[cid] = str(child_res.get("status") or "UNKNOWN")
        persisted = _ladder_load_record(account, execution_id) or dict(durable_record)
        for child in persisted.get("children", []) or []:
            if not isinstance(child, dict):
                continue
            cid = str(child.get("client_order_id") or "")
            child["submission_classification"] = cid_class.get(cid, "NOT_ATTEMPTED")
            if child.get("submission_classification") == "ACCEPTED":
                for rec in batch_records:
                    for child_res in rec.get("child_results", []) or []:
                        if isinstance(child_res, Mapping) and str(child_res.get("client_order_id") or "") == cid:
                            child["exchange_order_id"] = child_res.get("exchange_order_id")
                            child["batch_index"] = rec.get("batch_index")
        persisted["updated_at"] = int(time.time())
        persisted["batches"] = _json_safe(batch_records)
        if stopped_early:
            persisted["submission_state"] = "STOPPED_EARLY"
        elif rejected_count == 0 and unknown_count == 0:
            persisted["submission_state"] = "ACCEPTED"
        elif rejected_count > 0 and unknown_count == 0:
            persisted["submission_state"] = "PARTIAL_REJECTED"
        else:
            persisted["submission_state"] = "PARTIAL_UNKNOWN"
        _ladder_persist_atomic(_ladder_record_path(account, execution_id), persisted)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "ladder_persist_post_failed account=%s execution_id=%s err=%s",
            account, execution_id, sanitize_error_message(str(exc)),
        )

    planned_vwap = _vwap(
        [{"quantity": c.get("quantity"), "price": c.get("price")} for c in normalized_children],
        "quantity", "price",
    )
    accepted_vwap = (accepted_notional / accepted_qty) if accepted_qty > 0 else None

    partial = accepted_qty < requested_volume or rejected_count > 0 or unknown_count > 0 or stopped_early
    success = (not stopped_early) and rejected_count == 0 and unknown_count == 0 and not_attempted_count == 0

    try:
        ladder_result = CanonicalLadderResult(
            symbol=symbol,
            side=side,
            distribution=str(request.get("distribution") or "ladder"),
            requested_order_count=requested_order_count,
            submitted_order_count=accepted_count,
            requested_volume=_text(requested_volume),
            submitted_volume=_text(accepted_qty),
            batch_count=len(batches),
            verified=bool(success and accepted_count == requested_order_count),
            partial=partial,
            status="success" if success else ("partial" if partial else "unknown"),
            accepted_child_count=accepted_count,
            omitted_order_count=rejected_count + unknown_count + not_attempted_count,
            child_order_ids=list(accepted_order_ids),
            batches=batch_records,
            exchange_reason=exchange_reason,
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="ladder",
            exchange=name,
            account=account,
            code="LADDER_RESULT_CONSTRUCTION_FAILED",
            message=sanitize_error_message(str(exc)),
            data={
                "execution_id": execution_id,
                "batches": _json_safe(batch_records),
                "child_client_order_ids": [
                    str(c.get("client_order_id") or "") for c in prepared_children
                ],
            },
        )

    return make_success(
        operation="ladder",
        exchange=name,
        account=account,
        ladder=ladder_result,
        data={
            "execution_id": execution_id,
            "accepted_count": accepted_count,
            "rejected_count": rejected_count,
            "unknown_count": unknown_count,
            "not_attempted_count": not_attempted_count,
            # The MEXC spot agent publishes the bare names and the
            # /tradespot renderer reads those names. The Hyperliquid
            # ladder agent published only the ``*_count`` spellings, so
            # every count the renderer displayed defaulted to zero and a
            # 30-child ladder reported "Accepted: 0, Rejected: 0,
            # Unknown: 0, Not attempted: 0". Publish BOTH spellings so
            # either reader observes the truth.
            "accepted": accepted_count,
            "rejected": rejected_count,
            "unknown": unknown_count,
            "not_attempted": not_attempted_count,
            "planned_vwap": _text(planned_vwap or Decimal("0")),
            "accepted_vwap": _text(accepted_vwap) if accepted_vwap is not None else None,
            "child_client_order_ids": [
                str(c.get("client_order_id") or "") for c in prepared_children
            ],
        },
    )


# --------------------------------------------------------------------------
# Read-only reconciliation
# --------------------------------------------------------------------------
def _raw_spot_orders(wallet: str, history: bool) -> List[Dict[str, Any]]:
    """Return raw venue order rows for ``wallet`` (read-only)."""
    kind = "historicalOrders" if history else "openOrders"
    payload = _post_info({"type": kind, "user": wallet})
    rows: List[Dict[str, Any]] = []
    if isinstance(payload, list):
        rows = [dict(row) for row in payload if isinstance(row, Mapping)]
    elif isinstance(payload, Mapping):
        for key in ("orders", "rows", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                rows = [dict(row) for row in value if isinstance(row, Mapping)]
                break
    return rows


def _row_cloid(row: Mapping[str, Any]) -> str:
    """Return the cloid of a raw venue row (empty string when absent).

    ``openOrders`` returns the order fields at the top level, while
    ``historicalOrders`` nests them under an ``order`` object and puts the
    status alongside it. Both shapes must be handled, otherwise a filled
    or canceled ladder child can never be reconciled by cloid.
    """
    for key in ("cloid", "clientOrderId", "client_order_id"):
        value = row.get(key)
        if value:
            return str(value)
    nested = row.get("order")
    if isinstance(nested, Mapping):
        for key in ("cloid", "clientOrderId", "client_order_id"):
            value = nested.get(key)
            if value:
                return str(value)
    return ""


def reconcile_batch(
    account: str,
    symbol: str,
    expected_client_order_ids: List[str],
    known_exchange_order_ids: Optional[List[str]] = None,
    execution_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Read-only reconciliation against the live Hyperliquid spot account.

    Uses ONLY the read-only ``/info`` endpoints (``openOrders`` and
    ``historicalOrders``). NEVER submits, cancels, or retries.

    Classification (exactly one per expected child):
      FOUND_OPEN              the child is present in openOrders
      FOUND_FILLED            the child's newest history status is filled
      FOUND_CANCELED          the child's newest history status is canceled
      FOUND_OTHER_TERMINAL    the child's newest history status is terminal
                              but neither filled nor canceled
      NOT_FOUND               every applicable read succeeded and the child
                              was absent from both responses
      QUERY_UNKNOWN           a required read failed, so reconciliation is
                              itself incomplete
    """
    wallet, _secret = _lookup_credentials(account)
    if not wallet:
        raise ValueError(f"unknown Hyperliquid account '{account}'")

    remaining = {str(cid): index for index, cid in enumerate(expected_client_order_ids)}
    rows: Dict[int, Dict[str, Any]] = {}
    for index, cid in enumerate(expected_client_order_ids):
        rows[index] = {
            "index": index,
            "client_order_id": str(cid),
            "exchange_order_id": None,
            "classification": "NOT_FOUND",
            "exchange_status": None,
            "executed_qty": None,
            "cumulative_quote_qty": None,
            "query_source": None,
            "query_error": None,
        }
    for kid in known_exchange_order_ids or []:
        kid_s = str(kid or "")
        if kid_s and kid_s in remaining:
            rows[remaining[kid_s]]["exchange_order_id"] = kid_s

    query_failed = False
    query_error_msg: Optional[str] = None

    # --- open orders ---
    try:
        open_rows = _raw_spot_orders(wallet, history=False)
    except Exception as exc:  # noqa: BLE001
        open_rows = []
        query_failed = True
        query_error_msg = sanitize_error_message(str(exc))
    for row in open_rows:
        cloid = _row_cloid(row)
        if not cloid or cloid not in remaining:
            continue
        index = remaining.pop(cloid)
        rows[index]["classification"] = "FOUND_OPEN"
        rows[index]["exchange_status"] = "open"
        rows[index]["query_source"] = "openOrders"
        if row.get("oid") is not None:
            rows[index]["exchange_order_id"] = str(row.get("oid"))
        if row.get("sz") is not None:
            rows[index]["executed_qty"] = _text(_dec(row.get("sz")))

    # --- history (only for children still unresolved) ---
    if remaining:
        try:
            history_rows = _raw_spot_orders(wallet, history=True)
        except Exception as exc:  # noqa: BLE001
            history_rows = []
            query_failed = True
            query_error_msg = sanitize_error_message(str(exc))
        # Newest status per cloid wins.
        newest: Dict[str, Mapping[str, Any]] = {}
        for raw in history_rows:
            cloid = _row_cloid(raw)
            if not cloid:
                continue
            stamp = 0
            try:
                stamp = int(raw.get("statusTimestamp") or 0)
            except (TypeError, ValueError):
                stamp = 0
            previous = newest.get(cloid)
            if previous is None or stamp >= int(previous.get("_ts", 0)):
                raw = dict(raw)
                raw["_ts"] = stamp
                newest[cloid] = raw
        for cloid, index in list(remaining.items()):
            raw = newest.get(cloid)
            if raw is None:
                continue
            status = str(raw.get("status") or "").lower()
            if status == "filled":
                rows[index]["classification"] = "FOUND_FILLED"
            elif status in {"canceled", "cancelled", "expired", "rejected"}:
                rows[index]["classification"] = "FOUND_CANCELED"
            elif status:
                rows[index]["classification"] = "FOUND_OTHER_TERMINAL"
            else:
                continue
            rows[index]["exchange_status"] = str(raw.get("status") or "")
            rows[index]["query_source"] = "historicalOrders"
            order = raw.get("order") if isinstance(raw.get("order"), Mapping) else raw
            if order.get("oid") is not None:
                rows[index]["exchange_order_id"] = str(order.get("oid"))
            if order.get("sz") is not None:
                rows[index]["executed_qty"] = _text(_dec(order.get("sz")))

    if query_failed:
        for index, row in rows.items():
            if row["classification"] == "NOT_FOUND":
                row["classification"] = "QUERY_UNKNOWN"
                row["query_error"] = query_error_msg

    return [rows[index] for index in sorted(rows)]


def update_ladder_reconciliation(
    account: str,
    execution_id: str,
    reconciled: List[Dict[str, Any]],
    query_error: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Update the durable record with per-child reconciliation results."""
    record = _ladder_load_record(account, execution_id)
    if record is None:
        return None
    children = record.get("children") or []
    if not isinstance(children, list):
        return record
    by_cid = {c.get("client_order_id"): c for c in children if isinstance(c, dict)}
    now = int(time.time())
    for row in reconciled:
        cid = row.get("client_order_id")
        if cid in by_cid:
            by_cid[cid]["reconciliation_classification"] = row.get("classification")
            by_cid[cid]["exchange_order_id"] = (
                row.get("exchange_order_id") or by_cid[cid].get("exchange_order_id")
            )
            by_cid[cid]["last_reconciled_status"] = row.get("exchange_status")
    record["updated_at"] = now
    record["last_reconciliation_at"] = now
    if query_error:
        record["last_reconciliation_error"] = query_error
    try:
        _ladder_persist_atomic(_ladder_record_path(account, execution_id), record)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "ladder_persist_failed account=%s execution_id=%s err=%s",
            account, execution_id, sanitize_error_message(str(exc)),
        )
    return record


def list_unresolved_ladders(account: str) -> List[Dict[str, Any]]:
    """List durable ladder records whose submission is still unresolved.

    A record is unresolved iff at least one child has a
    ``submission_classification`` of UNKNOWN/NOT_ATTEMPTED, or a
    ``reconciliation_classification`` of QUERY_UNKNOWN.
    """
    base = _ladder_record_dir(account)
    if not base.exists():
        return []
    out: List[Dict[str, Any]] = []
    for path in sorted(base.glob("*.json")):
        try:
            validate_local_path(path)
            if not path.is_file():
                continue
            with open(path, "r", encoding="utf-8") as handle:
                record = json.load(handle)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(record, dict):
            continue
        children = record.get("children") or []
        unresolved = any(
            isinstance(child, dict)
            and (
                child.get("submission_classification") in {"UNKNOWN", "NOT_ATTEMPTED"}
                or child.get("reconciliation_classification") == "QUERY_UNKNOWN"
            )
            for child in children
        )
        if unresolved:
            out.append(record)
    return out


def _execute_reconcile_batch(account: str, request: Mapping[str, Any]) -> Any:
    """Read-only bridge: reconcile_batch via the standard execute() entry."""
    symbol = str(request.get("symbol") or "").strip().upper()
    if not symbol:
        return make_failure(
            operation="ladder_reconcile", exchange=name, account=account,
            code="MISSING_SYMBOL", message="reconcile requires `symbol`.",
        )
    expected = list(request.get("expected_client_order_ids") or [])
    if not expected:
        return make_failure(
            operation="ladder_reconcile", exchange=name, account=account,
            code="MISSING_EXPECTED_IDS", message="reconcile requires `expected_client_order_ids`.",
        )
    known = list(request.get("known_exchange_order_ids") or [])
    exec_id = request.get("execution_id")
    try:
        rows = reconcile_batch(
            account=account,
            symbol=symbol,
            expected_client_order_ids=expected,
            known_exchange_order_ids=known,
            execution_id=exec_id,
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="ladder_reconcile", exchange=name, account=account,
            code="HYPERLIQUID_SPOT_RECONCILE_FAILED", message=sanitize_error_message(str(exc)),
        )
    by_class: Dict[str, int] = {}
    for row in rows:
        key = str(row.get("classification") or "NOT_FOUND")
        by_class[key] = by_class.get(key, 0) + 1
    if isinstance(exec_id, str) and exec_id:
        try:
            update_ladder_reconciliation(account, exec_id, rows)
        except Exception:  # noqa: BLE001
            logger.exception("ladder_reconcile_update_failed account=%s execution_id=%s", account, exec_id)
    return make_success(
        operation="ladder_reconcile", exchange=name, account=account,
        data={"rows": rows, "summary": by_class, "execution_id": exec_id},
    )


def _execute_list_unresolved(account: str) -> Any:
    """Read-only bridge: list unresolved ladder records for an account."""
    try:
        records = list_unresolved_ladders(account)
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="ladder_list_unresolved", exchange=name, account=account,
            code="HYPERLIQUID_SPOT_LIST_UNRESOLVED_FAILED", message=sanitize_error_message(str(exc)),
        )
    return make_success(
        operation="ladder_list_unresolved", exchange=name, account=account,
        data={"records": records, "count": len(records)},
    )


def open_orders(symbol: str = "", account: str = "") -> List[Dict[str, Any]]:
    """Return the live spot open orders (read-only).

    The wizard's generic reconciliation buttons call this by name. It
    never submits and never cancels.
    """
    wallet, _secret = _lookup_credentials(account)
    if not wallet:
        return []
    try:
        rows = _raw_spot_orders(wallet, history=False)
    except Exception:  # noqa: BLE001
        return []
    markets = _spot_markets_by_coin()
    out: List[Dict[str, Any]] = []
    for row in rows:
        coin = str(row.get("coin") or "")
        market = markets.get(coin)
        if market is None:
            # Never surface a perpetual row in a spot reconciliation view.
            continue
        normalized = _normalize_order(row, market)
        if symbol and normalized.get("display_symbol") != str(symbol):
            continue
        out.append(normalized)
    return out


def all_orders(symbol: str = "", account: str = "") -> List[Dict[str, Any]]:
    """Return the recent spot order history (read-only).

    The wizard's generic reconciliation buttons call this by name. It
    never submits and never cancels.
    """
    wallet, _secret = _lookup_credentials(account)
    if not wallet:
        return []
    try:
        rows = _raw_spot_orders(wallet, history=True)
    except Exception:  # noqa: BLE001
        return []
    markets = _spot_markets_by_coin()
    out: List[Dict[str, Any]] = []
    for raw in rows:
        order = raw.get("order") if isinstance(raw.get("order"), Mapping) else raw
        if not isinstance(order, Mapping):
            continue
        coin = str(order.get("coin") or "")
        market = markets.get(coin)
        if market is None:
            continue
        merged = dict(order)
        if raw.get("status") is not None:
            merged["status"] = raw.get("status")
        normalized = _normalize_order(merged, market)
        if symbol and normalized.get("display_symbol") != str(symbol):
            continue
        out.append(normalized)
    return out
