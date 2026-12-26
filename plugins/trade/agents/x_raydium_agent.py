"""Raydium exchange agent.

Raydium Perps is a white-label deployment on top of Orderly Network.
This agent keeps all Raydium/Orderly-specific credential discovery,
authenticated request signing, response parsing, and normalization local
to the exchange module so TradeDesk and the Telegram wizard remain fully
exchange-agnostic.

Configured accounts are discovered from either the live environment or
the installation .env file using complete credential triples:

- RAYDIUM_<ACCOUNT>_ACCOUNT_ID
- RAYDIUM_<ACCOUNT>_API_KEY
- RAYDIUM_<ACCOUNT>_SECRET_KEY
"""

from __future__ import annotations

from paths import env_file
from plugins.trade.candles import handle_candles_operation, has_native_candles

import base64
import json
import logging
import math
import os
import re
import time
import uuid
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import requests
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..canonical import (
    CanonicalCancelGroupResult,
    CanonicalInstrument,
    CanonicalLadderResult,
    CanonicalMarketPrice,
    CanonicalOrderGroup,
    CanonicalOrderResult,
    CanonicalPortfolioSummary,
    CanonicalPosition,
    CanonicalPositionActionResult,
    CanonicalResponse,
    CanonicalTickersBatch,
    make_failure,
    make_success,
    normalize_balance,
    sanitize_error_message,
)
from plugins.trade.canonical import native_funding_text

logger = logging.getLogger(__name__)

name = "raydium"
DEFAULT_API_BASE = "https://api.orderly.org"
API_TIMEOUT_SECONDS = 20
RAYDIUM_LADDER_BATCH_SIZE = 10
RAYDIUM_LADDER_BATCH_INTERVAL_SECONDS = 1.2
_ALIAS_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")
_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BASE58_INDEX = {ch: index for index, ch in enumerate(_BASE58_ALPHABET)}




def _load_dotenv_values(path: Path) -> Dict[str, str]:
    if not path.is_file():
        return {}
    values: Dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        try:
            text = path.read_text(encoding="latin-1")
        except OSError:
            return {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = value[1:-1].replace("\\\"", '"').replace("\\\\", "\\")
        values[key] = value
    return values


def _combined_env(prefix: str) -> Dict[str, str]:
    values: Dict[str, str] = {}
    for key, value in _load_dotenv_values(env_file()).items():
        if key.startswith(prefix):
            values.setdefault(key, (value or "").strip())
    return values


def _discover_accounts() -> List[str]:
    env_values = _combined_env("RAYDIUM_")
    grouped: Dict[str, Dict[str, str]] = {}
    for key, value in env_values.items():
        if not value or not key.startswith("RAYDIUM_"):
            continue
        remainder = key[len("RAYDIUM_"):]
        field = None
        alias = ""
        for suffix in ("_ACCOUNT_ID", "_API_KEY", "_SECRET_KEY"):
            if remainder.endswith(suffix):
                alias = remainder[: -len(suffix)]
                field = suffix[1:]
                break
        if field is None or not alias or not _ALIAS_PATTERN.match(alias):
            continue
        grouped.setdefault(alias, {})[field] = value
    valid: List[str] = []
    for alias, fields in grouped.items():
        if fields.get("ACCOUNT_ID") and fields.get("API_KEY") and fields.get("SECRET_KEY"):
            valid.append(alias.lower())
    return sorted(valid)


def list_accounts() -> List[str]:
    return _discover_accounts()


def _lookup_credentials(account: str) -> Optional[Dict[str, str]]:
    alias = str(account or "").strip().upper()
    if not alias or not _ALIAS_PATTERN.match(alias):
        return None
    env_values = _combined_env("RAYDIUM_")
    account_id = env_values.get(f"RAYDIUM_{alias}_ACCOUNT_ID", "").strip()
    api_key = env_values.get(f"RAYDIUM_{alias}_API_KEY", "").strip()
    secret_key = env_values.get(f"RAYDIUM_{alias}_SECRET_KEY", "").strip()
    if not account_id or not api_key or not secret_key:
        return None
    if not api_key.startswith("ed25519:"):
        api_key = f"ed25519:{api_key}"
    return {
        "account": alias.lower(),
        "account_id": account_id,
        "api_key": api_key,
        "secret_key": secret_key,
        "base_url": DEFAULT_API_BASE,
    }


def capabilities() -> List[str]:
    return [
        "candles",
        "balance",
        "positions_orders",
        "new_order",
        "ladder",
        "cancel_orders",
        "cancel_order_group",
        "positions_management",
        "set_tp",
        "set_sl",
        "close_position",
        "resolve_instrument",
        "list_instruments",
        "market_price",
        "get_tickers",
    ]


def _base58_decode(value: str) -> bytes:
    text = str(value or "").strip()
    if text.lower().startswith("ed25519:"):
        text = text.split(":", 1)[1].strip()
    if not text:
        raise ValueError("empty base58 value")
    number = 0
    for char in text:
        if char not in _BASE58_INDEX:
            raise ValueError("invalid base58 character")
        number = number * 58 + _BASE58_INDEX[char]
    decoded = b"" if number == 0 else number.to_bytes((number.bit_length() + 7) // 8, "big")
    leading_zeros = len(text) - len(text.lstrip("1"))
    return b"\x00" * leading_zeros + decoded


def _private_key_from_credentials(credentials: Dict[str, str]) -> Ed25519PrivateKey:
    secret_bytes = _base58_decode(credentials["secret_key"])
    if len(secret_bytes) < 32:
        raise ValueError("RAYDIUM secret key is too short")
    return Ed25519PrivateKey.from_private_bytes(secret_bytes[:32])


def _private_get(credentials: Dict[str, str], path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    query = urlencode(params or {}, doseq=True)
    path_with_query = path if not query else f"{path}?{query}"
    url = f"{credentials['base_url'].rstrip('/')}{path_with_query}"
    timestamp = str(int(time.time() * 1000))
    message = f"{timestamp}GET{path_with_query}"
    private_key = _private_key_from_credentials(credentials)
    signature = base64.urlsafe_b64encode(private_key.sign(message.encode("utf-8"))).decode("utf-8")
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "orderly-account-id": credentials["account_id"],
        "orderly-key": credentials["api_key"],
        "orderly-timestamp": timestamp,
        "orderly-signature": signature,
    }
    response = requests.get(url, headers=headers, timeout=API_TIMEOUT_SECONDS)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("Raydium response was not an object")
    if payload.get("success") is False:
        raise RuntimeError(str(payload.get("message") or payload.get("msg") or "Raydium request failed"))
    return payload


def _serialize_payload(payload: Any) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False, sort_keys=False)


def _signed_post(credentials: Dict[str, str], path: str, payload: Any) -> Dict[str, Any]:
    body = _serialize_payload(payload)
    timestamp = str(int(time.time() * 1000))
    message = f"{timestamp}POST{path}{body}"
    private_key = _private_key_from_credentials(credentials)
    signature = base64.urlsafe_b64encode(private_key.sign(message.encode("utf-8"))).decode("utf-8")
    url = f"{credentials['base_url'].rstrip('/')}{path}"
    headers = {
        "Content-Type": "application/json",
        "orderly-account-id": credentials["account_id"],
        "orderly-key": credentials["api_key"],
        "orderly-timestamp": timestamp,
        "orderly-signature": signature,
    }
    response = requests.post(url, headers=headers, data=body, timeout=API_TIMEOUT_SECONDS)
    try:
        response.raise_for_status()
    except requests.exceptions.HTTPError as exc:
        try:
            error_payload = response.json()
        except (ValueError, TypeError):
            error_payload = None

        if isinstance(error_payload, dict):
            error_code = error_payload.get("code")
            error_message = (
                error_payload.get("message")
                or error_payload.get("msg")
            )
            if isinstance(error_message, str) and error_message:
                detail = sanitize_error_message(
                    error_message[:500]
                )
                code = (
                    str(error_code)
                    if isinstance(error_code, int)
                    else "UNKNOWN"
                )
                raise RuntimeError(
                    f"Orderly HTTP {response.status_code} "
                    f"[{code}]: {detail}"
                ) from exc
        raise

    payload_obj = response.json()
    if not isinstance(payload_obj, dict):
        raise RuntimeError("Raydium response was not an object")
    if payload_obj.get("success") is False:
        raise RuntimeError(str(payload_obj.get("message") or payload_obj.get("msg") or "Raydium request failed"))
    return payload_obj


def _signed_delete(credentials: Dict[str, str], path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    query = urlencode(params or {}, doseq=True)
    path_with_query = path if not query else f"{path}?{query}"
    timestamp = str(int(time.time() * 1000))
    message = f"{timestamp}DELETE{path_with_query}"
    private_key = _private_key_from_credentials(credentials)
    signature = base64.urlsafe_b64encode(private_key.sign(message.encode("utf-8"))).decode("utf-8")
    url = f"{credentials['base_url'].rstrip('/')}{path_with_query}"
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "orderly-account-id": credentials["account_id"],
        "orderly-key": credentials["api_key"],
        "orderly-timestamp": timestamp,
        "orderly-signature": signature,
    }
    response = requests.delete(url, headers=headers, timeout=API_TIMEOUT_SECONDS)
    response.raise_for_status()
    payload_obj = response.json()
    if not isinstance(payload_obj, dict):
        raise RuntimeError("Raydium response was not an object")
    if payload_obj.get("success") is False:
        raise RuntimeError(str(payload_obj.get("message") or payload_obj.get("msg") or "Raydium request failed"))
    return payload_obj


def _quantize_2(value: Any) -> str:
    decimal_value = Decimal(str(value or "0"))
    return format(decimal_value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def _decimal_or_zero(value: Any) -> Decimal:
    try:
        return Decimal(str(value or "0"))
    except Exception:
        return Decimal("0")


def _decimal_text(value: Any) -> str:
    decimal_value = _decimal_or_zero(value)
    rendered = format(decimal_value.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".") or "0"
    return rendered


def _decimal_places(value: Any) -> int:
    text = str(value or "").strip()
    if not text:
        return 0
    try:
        # Use Decimal to handle both "0.00001" and "1e-05" without losing
        # significant precision (a naive str split strips trailing zeros that
        # are part of the actual precision, e.g. "0.10" -> 1 instead of 2).
        decimal_value = Decimal(text)
    except Exception:
        return 0
    sign, digits, exponent = decimal_value.as_tuple()
    exponent = int(exponent)
    if exponent >= 0:
        return max(0, -exponent)
    return -exponent


def _format_decimal_places(value: Decimal, places: int) -> str:
    quantum = Decimal("1").scaleb(-places)
    quantized = value.quantize(quantum, rounding=ROUND_HALF_UP)
    if places <= 0:
        return format(quantized, ".0f")
    return format(quantized, f".{places}f")


def _quantize_down(value: Decimal, places: int) -> Decimal:
    quantum = Decimal("1").scaleb(-max(0, places))
    return value.quantize(quantum, rounding=ROUND_DOWN)


def _symbol_from_orderly(symbol: Any) -> str:
    text = str(symbol or "").strip().upper()
    if text.startswith("PERP_") and text.endswith("_USDC"):
        return text[len("PERP_") : -len("_USDC")]
    return text


def _orderly_symbol(symbol: Any) -> str:
    text = str(symbol or "").strip().upper().replace("-", "_").replace("/", "_")
    if not text:
        return text
    if text.startswith("PERP_"):
        # Orderly uses a case-sensitive lowercase broker suffix
        # for Mythos instruments.
        if text.endswith("_MYTHOS"):
            return text[:-len("_MYTHOS")] + "_mythos"
        return text
    # Friendly forms: ZEC, ZECUSD, ZEC_USDC, ZECUSDT → PERP_ZEC_USDC
    base = text
    for q in ("_USDC", "_USDT", "_USD", "USDC", "USDT", "USD"):
        if base.endswith(q) and len(base) > len(q):
            candidate = base[: -len(q)].rstrip("_")
            if candidate:
                base = candidate
                break
    return f"PERP_{base}_USDC"


def _tick_decimals(value: Any) -> int:
    return _decimal_places(value)


def _public_get(path: str) -> Dict[str, Any]:
    url = f"{DEFAULT_API_BASE.rstrip('/')}{path}"
    response = requests.get(url, timeout=API_TIMEOUT_SECONDS)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("Raydium public response was not an object")
    if payload.get("success") is False:
        raise RuntimeError(str(payload.get("message") or payload.get("msg") or "Raydium public request failed"))
    return payload


def _fetch_symbol_rules(symbols: List[str]) -> Dict[str, Dict[str, Any]]:
    rules: Dict[str, Dict[str, Any]] = {}
    for symbol in sorted({str(item or '').strip().upper() for item in symbols if str(item or '').strip()}):
        orderly_symbol = _orderly_symbol(symbol)
        try:
            payload = _public_get(f"/v1/public/info/{orderly_symbol}")
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                continue
            rules[orderly_symbol] = {
                "symbol": _symbol_from_orderly(data.get("symbol") or orderly_symbol),
                "price_precision": _tick_decimals(data.get("quote_tick")),
                "size_precision": _tick_decimals(data.get("base_tick")),
            }
        except Exception as exc:  # noqa: BLE001
            logger.info("Raydium symbol rules lookup failed for %s: %s", orderly_symbol, exc)
    return rules


def _resolve_symbol_metadata(symbol: Any) -> Dict[str, Any]:
    orderly_symbol = _orderly_symbol(symbol)
    payload = _public_get(f"/v1/public/info/{orderly_symbol}")
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise RuntimeError("Raydium symbol metadata was unavailable")
    mark_price = _decimal_or_zero(data.get("mark_price") if data.get("mark_price") is not None else data.get("markPrice"))
    if mark_price <= 0:
        try:
            futures_payload = _public_get(f"/v1/public/futures/{orderly_symbol}")
            futures_data = futures_payload.get("data") if isinstance(futures_payload, dict) else None
            if isinstance(futures_data, dict):
                mark_price = _decimal_or_zero(
                    futures_data.get("mark_price")
                    if futures_data.get("mark_price") is not None
                    else futures_data.get("markPrice")
                    if futures_data.get("markPrice") is not None
                    else futures_data.get("index_price")
                    if futures_data.get("index_price") is not None
                    else futures_data.get("indexPrice")
                )
        except Exception as exc:  # noqa: BLE001
            logger.info("Raydium futures price lookup failed for %s: %s", orderly_symbol, exc)
    return {
        "symbol": orderly_symbol,
        "display_symbol": _symbol_from_orderly(data.get("symbol") or orderly_symbol),
        "price_precision": _tick_decimals(data.get("quote_tick")),
        "size_precision": _tick_decimals(data.get("base_tick")),
        "_ladder_raw_constraints": {
            "quote_tick": data.get("quote_tick"),
            "base_tick": data.get("base_tick"),
            "min_quantity": (
                data.get("base_min")
                if data.get("base_min") is not None
                else data.get("min_quantity")
            ),
            "min_notional": data.get("min_notional"),
        },
        "quote_tick": _decimal_or_zero(data.get("quote_tick")),
        "base_tick": _decimal_or_zero(data.get("base_tick")),
        "min_quantity": _decimal_or_zero(data.get("base_min") if data.get("base_min") is not None else data.get("min_quantity")),
        "min_notional": _decimal_or_zero(data.get("min_notional")),
        "price_scope": _decimal_or_zero(data.get("price_scope")),
        "mark_price": mark_price,
        "quote_currency": str(data.get("quote_ticker") or data.get("quote_token") or "USDC"),
        "base_currency": str(data.get("base_ticker") or data.get("base_token") or _symbol_from_orderly(orderly_symbol)),
    }


def _resolve_request_value(request: Dict[str, Any], name: str, *, aliases: Optional[List[str]] = None) -> Any:
    raw_structured = request.get("structured_request")
    structured: Dict[str, Any] = raw_structured if isinstance(raw_structured, dict) else {}
    keys = [name] + list(aliases or [])
    chosen = None
    for key in keys:
        top = request.get(key)
        nested = structured.get(key)
        if top not in {None, ""} and nested not in {None, ""} and str(top) != str(nested):
            raise ValueError(f"Conflicting values for '{name}'")
        value = top if top not in {None, ""} else nested
        if value not in {None, ""}:
            chosen = value
            break
    return chosen


def _normalize_positions(rows: Any, symbol_rules: Optional[Dict[str, Dict[str, Any]]] = None) -> List[CanonicalPosition]:
    if not isinstance(rows, list):
        return []
    positions: List[CanonicalPosition] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        size = _decimal_or_zero(row.get("position_qty"))
        if size == 0:
            continue
        entry = _decimal_or_zero(row.get("average_open_price"))
        mark = _decimal_or_zero(
            row.get("mark_price")
            if row.get("mark_price") not in (None, "")
            else row.get("markPrice")
        )
        # Prefer full mark-to-entry unrealized PnL when mark is present.
        # Orderly ``unsettled_pnl`` is relative to ``settle_price`` (last
        # funding settlement), NOT average open — so a short that is
        # underwater vs entry can still show a large positive unsettled
        # value (HYPE short entry ~81.8 / mark ~85 → true uPnL negative,
        # unsettled_pnl was +232). Display what traders expect: entry MTM.
        if mark > 0 and entry > 0:
            # Signed qty: long>0 → (mark-entry)*size; short<0 → same formula.
            pnl_value = ((mark - entry) * size).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        else:
            # Prefer reported unsettled only when mark is unavailable — never invent 0.
            raw_pnl = row.get("unsettled_pnl")
            if raw_pnl in (None, ""):
                pnl_value = None
            else:
                pnl_value = _decimal_or_zero(raw_pnl).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
        if pnl_value is None:
            pnl_text = ""
        else:
            pnl_text = _decimal_text(pnl_value)
            if pnl_value > 0:
                pnl_text = f"+{pnl_text}"
        orderly_symbol = _orderly_symbol(row.get("symbol"))
        rule = (symbol_rules or {}).get(orderly_symbol, {})
        symbol = str(rule.get("symbol") or _symbol_from_orderly(row.get("symbol"))).strip().upper()
        size_precision = int(rule.get("size_precision") or _decimal_places(row.get("position_qty")))
        price_precision = int(rule.get("price_precision") or _decimal_places(row.get("average_open_price")))
        positions.append(CanonicalPosition(
            symbol=symbol,
            side="long" if size > 0 else "short",
            size=_format_decimal_places(abs(size), size_precision),
            entry_price=_format_decimal_places(entry, price_precision) if entry > 0 else "0",
            pnl=pnl_text, pnl_usd=pnl_text,
            funding_amount=native_funding_text(row.get("accrued_funding_fee")),
            mark=_format_decimal_places(mark, price_precision) if mark > 0 else None,
            exchange_instrument=orderly_symbol or None,
        ))
    positions.sort(key=lambda item: (item.symbol, item.side))
    return positions


def _remaining_order_quantity(row: Dict[str, Any]) -> Decimal:
    quantity = _decimal_or_zero(
        row.get("leaves_qty")
        if row.get("leaves_qty") is not None
        else row.get("visible_quantity")
        if row.get("visible_quantity") is not None
        else row.get("quantity")
        if row.get("quantity") is not None
        else row.get("order_quantity")
    )
    executed = _decimal_or_zero(
        row.get("total_executed_quantity")
        if row.get("total_executed_quantity") is not None
        else row.get("executed")
        if row.get("executed") is not None
        else 0
    )
    return quantity if row.get("leaves_qty") is not None else max(Decimal("0"), quantity - executed)


def _aggregate_orders(rows: Any, symbol_rules: Optional[Dict[str, Dict[str, Any]]] = None) -> tuple[int, List[CanonicalOrderGroup]]:
    if not isinstance(rows, list):
        return (0, [])
    grouped: Dict[tuple[str, str, str], Dict[str, Any]] = {}
    open_count = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        status = str(row.get("status") or "").strip().upper()
        if status not in {"NEW", "PARTIAL_FILLED", "INCOMPLETE"}:
            continue
        remaining = _remaining_order_quantity(row)
        if remaining <= 0:
            continue
        orderly_symbol = _orderly_symbol(row.get("symbol"))
        rule = (symbol_rules or {}).get(orderly_symbol, {})
        symbol = str(rule.get("symbol") or _symbol_from_orderly(row.get("symbol"))).strip().upper()
        side = str(row.get("side") or "").strip().lower()
        if side not in {"buy", "sell"}:
            continue
        # Ordinary open book orders are entry limits. Algo TP/SL live on a
        # separate endpoint and are not mixed into this aggregation.
        otype = str(row.get("order_type") or row.get("type") or "LIMIT").strip().upper()
        reduce_only = bool(row.get("reduce_only"))
        if reduce_only and otype in {"STOP", "TAKE_PROFIT", "STOP_MARKET", "TAKE_PROFIT_MARKET"}:
            classification = "stop_loss" if "STOP" in otype and "TAKE" not in otype else "take_profit"
        elif reduce_only:
            classification = "other"
        else:
            classification = "entry_limit"
        price = _decimal_or_zero(row.get("order_price") if row.get("order_price") is not None else row.get("price"))
        open_count += 1
        key = (symbol, side, classification)
        group = grouped.setdefault(key, {
            "symbol": symbol,
            "side": side,
            "classification": classification,
            "count": 0,
            "size": Decimal("0"),
            "notional": Decimal("0"),
            "min_price": None,
            "max_price": None,
            "price_precision": 0,
            "size_precision": int(rule.get("size_precision") or 0),
            "order_ids": [],
            "reduce_only": reduce_only,
            "exchange_instrument": orderly_symbol or None,
        })
        group["count"] += 1
        group["size"] += remaining
        group["notional"] += remaining * price
        group["price_precision"] = max(int(group.get("price_precision") or 0), int(rule.get("price_precision") or _decimal_places(price)))
        group["min_price"] = price if group["min_price"] is None or price < group["min_price"] else group["min_price"]
        group["max_price"] = price if group["max_price"] is None or price > group["max_price"] else group["max_price"]
        oid = row.get("order_id") or row.get("orderId")
        try:
            if oid is not None:
                group["order_ids"].append(int(oid))
        except Exception:  # noqa: BLE001
            pass
    display_map = {
        "take_profit": "TAKE PROFIT",
        "stop_loss": "STOP LOSS",
        "trigger": "TRIGGER",
        "other": "OTHER",
    }
    groups: List[CanonicalOrderGroup] = []
    for group in grouped.values():
        total_size: Decimal = group["size"]
        vwap = (group["notional"] / total_size) if total_size else Decimal("0")
        classification = group["classification"]
        side_u = str(group["side"]).upper()
        groups.append(CanonicalOrderGroup(
            symbol=group["symbol"],
            side=group["side"],
            order_count=int(group["count"]),
            total_size=_format_decimal_places(total_size, int(group.get("size_precision") or _decimal_places(total_size))),
            vwap=_format_decimal_places(vwap, int(group.get("price_precision") or 0)),
            min_price=_decimal_text(group["min_price"]),
            max_price=_decimal_text(group["max_price"]),
            classification=classification,
            display_type=display_map.get(classification) or f"{side_u} LIMIT",
            reduce_only=bool(group.get("reduce_only")),
            order_ids=list(group["order_ids"]) or None,
            exchange_instrument=group.get("exchange_instrument"),
        ))
    groups.sort(key=lambda item: (item.symbol, item.classification, item.side))
    return (open_count, groups)


def _extract_usdc_holding(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    data = payload.get("data") if isinstance(payload, dict) else None
    holding = data.get("holding") if isinstance(data, dict) else None
    if not isinstance(holding, list):
        return None
    for row in holding:
        if isinstance(row, dict) and str(row.get("token") or row.get("coin") or "").strip().upper() == "USDC":
            return row
    return None


def _balance(account: str) -> CanonicalResponse:
    credentials = _lookup_credentials(account)
    if credentials is None:
        return make_failure(operation="balance", exchange=name, account=account, code="ACCOUNT_NOT_FOUND", message="Raydium account is not configured.")
    try:
        payload = _private_get(credentials, "/v1/client/holding")
        row = _extract_usdc_holding(payload)
        if row is None:
            raise RuntimeError("USDC holding row was not present")
        total = row.get("holding") or row.get("balance") or "0"
        withdrawable = row.get("available_balance") or row.get("available") or total
        margin_used = row.get("frozen_holding") or row.get("holding_locked") or "0"
        portfolio_summary = CanonicalPortfolioSummary(
            account_value=_quantize_2(total),
            withdrawable=_quantize_2(withdrawable),
            margin_used=_quantize_2(margin_used),
            total_position_value="0.00",
            unit="USDC",
        )
        return make_success(
            operation="balance",
            exchange=name,
            account=credentials["account"],
            balance=normalize_balance(total, "USDC"),
            portfolio_summary=portfolio_summary,
            positions=[],
        )
    except Exception as exc:
        return make_failure(operation="balance", exchange=name, account=account, code="RAYDIUM_ERROR", message=sanitize_error_message(str(exc)))


def _fetch_open_orders(credentials: Dict[str, str]) -> List[Dict[str, Any]]:
    orders_payload = _private_get(credentials, "/v1/orders", {"status": "NEW", "size": 100})
    orders_rows = ((orders_payload.get("data") or {}).get("rows") if isinstance(orders_payload, dict) else None)
    if not isinstance(orders_rows, list):
        orders_rows = []
    meta = ((orders_payload.get("data") or {}).get("meta") if isinstance(orders_payload, dict) else None)
    total = int((meta or {}).get("total") or len(orders_rows) or 0) if isinstance(meta, dict) else len(orders_rows)
    page = 1
    while len(orders_rows) < total:
        page += 1
        page_payload = _private_get(credentials, "/v1/orders", {"status": "NEW", "size": 100, "page": page})
        page_rows = ((page_payload.get("data") or {}).get("rows") if isinstance(page_payload, dict) else None)
        if not isinstance(page_rows, list) or not page_rows:
            break
        orders_rows.extend(page_rows)
    return orders_rows


def _fetch_algo_orders(credentials: Dict[str, str], symbol: Optional[str] = None) -> List[Dict[str, Any]]:
    params: Dict[str, Any] = {"status": "INCOMPLETE", "size": 100}
    if symbol:
        params["symbol"] = _orderly_symbol(symbol)
    payload = _private_get(credentials, "/v1/algo/orders", params)
    rows = ((payload.get("data") or {}).get("rows") if isinstance(payload, dict) else None)
    if not isinstance(rows, list):
        rows = []
    return rows


def _extract_protection_from_algo_orders(algo_orders: List[Dict[str, Any]], symbol: str, closing_side: str) -> Dict[str, List[Dict[str, Any]]]:
    result: Dict[str, List[Dict[str, Any]]] = {"tp": [], "sl": []}
    target_symbol = _orderly_symbol(symbol)
    target_side = closing_side.upper()
    for algo in algo_orders:
        if not isinstance(algo, dict):
            continue
        if _orderly_symbol(algo.get("symbol")) != target_symbol:
            continue
        children = algo.get("child_orders")
        if not isinstance(children, list):
            continue
        for child in children:
            if not isinstance(child, dict):
                continue
            if str(child.get("side") or "").strip().upper() != target_side:
                continue
            if not bool(child.get("reduce_only")):
                continue
            if str(child.get("type") or "").strip().upper() != "CLOSE_POSITION":
                continue
            algo_type = str(child.get("algo_type") or child.get("algoType") or "").strip().upper()
            if algo_type == "TAKE_PROFIT":
                result["tp"].append({"algo_order_id": algo.get("algo_order_id") or algo.get("order_id"), "trigger_price": child.get("trigger_price")})
            elif algo_type == "STOP_LOSS":
                result["sl"].append({"algo_order_id": algo.get("algo_order_id") or algo.get("order_id"), "trigger_price": child.get("trigger_price")})
    return result


def _overlay_position_protection(positions: List[CanonicalPosition], algo_orders: List[Dict[str, Any]]) -> List[CanonicalPosition]:
    updated: List[CanonicalPosition] = []
    for position in positions:
        closing_side = "SELL" if position.side == "long" else "BUY"
        # Match algo orders on Orderly native id when present.
        match_sym = str(position.exchange_instrument or position.symbol or "")
        protection = _extract_protection_from_algo_orders(algo_orders, match_sym, closing_side)
        tp_orders = protection["tp"]
        sl_orders = protection["sl"]
        updated.append(CanonicalPosition(
            symbol=position.symbol,
            side=position.side,
            size=position.size,
            entry_price=position.entry_price,
            pnl=position.pnl, pnl_usd=getattr(position, 'pnl_usd', None),
            funding_amount=position.funding_amount,
            funding_currency=position.funding_currency,
            mark=position.mark,
            exchange_instrument=position.exchange_instrument,
            tp=str(tp_orders[0].get("trigger_price")) if tp_orders and tp_orders[0].get("trigger_price") is not None else None,
            sl=str(sl_orders[0].get("trigger_price")) if sl_orders and sl_orders[0].get("trigger_price") is not None else None,
            tp_count=len(tp_orders) or None,
            sl_count=len(sl_orders) or None,
        ))
    return updated


def _find_current_position(credentials: Dict[str, str], symbol: str) -> Optional[CanonicalPosition]:
    positions_payload = _private_get(credentials, "/v1/positions")
    positions_rows = ((positions_payload.get("data") or {}).get("rows") if isinstance(positions_payload, dict) else None)
    symbol_rules = _fetch_symbol_rules([symbol])
    positions = _normalize_positions(positions_rows, symbol_rules=symbol_rules)
    for position in positions:
        if position.symbol == str(symbol or "").strip().upper():
            return position
    return None


def _position_action_result(*, operation: str, symbol: str, verified: bool, price: Optional[str] = None, removed: Optional[bool] = None, status: str = "success", exchange_order_id: Optional[int] = None, current_side: Optional[str] = None, current_size: Optional[str] = None, message: Optional[str] = None) -> CanonicalPositionActionResult:
    return CanonicalPositionActionResult(
        operation=operation,
        symbol=symbol,
        verified=verified,
        price=price,
        removed=removed,
        status=status,
        exchange_order_id=exchange_order_id,
        current_side=current_side,
        current_size=current_size,
        message=message,
    )


def _numeric_trigger_price(price: Decimal, price_precision: int) -> int | float:
    quantized_price = _quantize_down(price, price_precision)
    return int(quantized_price) if quantized_price == quantized_price.to_integral_value() else float(quantized_price)


def _build_tp_sl_algo_payload(*, symbol: str, side: str, tp_price: Optional[Decimal], sl_price: Optional[Decimal], metadata: Dict[str, Any]) -> Dict[str, Any]:
    price_precision = int(metadata.get("price_precision") or 0)
    child_orders: List[Dict[str, Any]] = []
    if tp_price is not None and tp_price > 0:
        child_orders.append({
            "symbol": _orderly_symbol(symbol),
            "algo_type": "TAKE_PROFIT",
            "side": side.upper(),
            "type": "CLOSE_POSITION",
            "trigger_price": _numeric_trigger_price(tp_price, price_precision),
            "trigger_price_type": "MARK_PRICE",
            "reduce_only": True,
        })
    if sl_price is not None and sl_price > 0:
        child_orders.append({
            "symbol": _orderly_symbol(symbol),
            "algo_type": "STOP_LOSS",
            "side": side.upper(),
            "type": "CLOSE_POSITION",
            "trigger_price": _numeric_trigger_price(sl_price, price_precision),
            "trigger_price_type": "MARK_PRICE",
            "reduce_only": True,
        })
    return {
        "symbol": _orderly_symbol(symbol),
        "algo_type": "POSITIONAL_TP_SL",
        "trigger_price_type": "MARK_PRICE",
        "child_orders": child_orders,
    }


def _positions_orders(account: str) -> CanonicalResponse:
    credentials = _lookup_credentials(account)
    if credentials is None:
        return make_failure(operation="positions_orders", exchange=name, account=account, code="ACCOUNT_NOT_FOUND", message="Raydium account is not configured.")
    try:
        positions_payload = _private_get(credentials, "/v1/positions")
        orders_rows = _fetch_open_orders(credentials)
        positions_rows = ((positions_payload.get("data") or {}).get("rows") if isinstance(positions_payload, dict) else None)
        symbols: List[str] = []
        if isinstance(positions_rows, list):
            symbols.extend(str(row.get("symbol") or "") for row in positions_rows if isinstance(row, dict))
        symbols.extend(str(row.get("symbol") or "") for row in orders_rows if isinstance(row, dict))
        symbol_rules = _fetch_symbol_rules(symbols)
        positions = _normalize_positions(positions_rows, symbol_rules=symbol_rules)
        # Soft-fetch algo TP/SL so positions_orders matches positions_management.
        try:
            algo_orders = _fetch_algo_orders(credentials, None)
        except Exception:  # noqa: BLE001
            algo_orders = []
        if algo_orders:
            positions = _overlay_position_protection(positions, algo_orders)
        open_order_count, order_groups = _aggregate_orders(orders_rows, symbol_rules=symbol_rules)
        return make_success(
            operation="positions_orders",
            exchange=name,
            account=credentials["account"],
            positions=positions,
            open_order_count=open_order_count,
            order_groups=order_groups,
        )
    except Exception as exc:
        return make_failure(operation="positions_orders", exchange=name, account=account, code="RAYDIUM_ERROR", message=sanitize_error_message(str(exc)))


def _verify_order(orders: List[Dict[str, Any]], *, symbol: str, side: str, submitted_price: str, submitted_volume: str) -> tuple[bool, Optional[int]]:
    target_symbol = _orderly_symbol(symbol)
    target_side = side.upper()
    for row in orders:
        if not isinstance(row, dict):
            continue
        if _orderly_symbol(row.get("symbol")) != target_symbol:
            continue
        if str(row.get("side") or "").strip().upper() != target_side:
            continue
        price = _decimal_text(row.get("order_price") if row.get("order_price") is not None else row.get("price"))
        remaining = _remaining_order_quantity(row)
        if price != _decimal_text(submitted_price):
            continue
        if _decimal_text(remaining) != _decimal_text(submitted_volume):
            continue
        try:
            return True, int(str(row.get("order_id") or 0))
        except Exception:
            return True, None
    return False, None


def _build_order_payload(metadata: Dict[str, Any], *, side: str, order_type: str, requested_volume: Decimal, requested_price: Decimal, reduce_only: bool = False, client_order_id: Optional[str] = None) -> Dict[str, Any]:
    price_precision = int(metadata.get("price_precision") or 0)
    size_precision = int(metadata.get("size_precision") or 0)
    order_type_upper = str(order_type or "").strip().upper()
    submitted_price = _quantize_down(requested_price, price_precision) if order_type_upper == "LIMIT" else Decimal("0")
    submitted_volume = _quantize_down(requested_volume, size_precision)
    min_quantity = _decimal_or_zero(metadata.get("min_quantity"))
    min_notional = _decimal_or_zero(metadata.get("min_notional"))
    if submitted_volume <= 0:
        raise ValueError("INVALID_VOLUME")
    if min_quantity > 0 and submitted_volume < min_quantity:
        raise ValueError("VOLUME_BELOW_MINIMUM")
    effective_price = submitted_price if order_type_upper == "LIMIT" else _decimal_or_zero(metadata.get("mark_price"))
    if min_notional > 0 and effective_price > 0 and (effective_price * submitted_volume) < min_notional:
        raise ValueError("NOTIONAL_BELOW_MINIMUM")
    mark_price = _decimal_or_zero(metadata.get("mark_price"))
    price_scope = _decimal_or_zero(metadata.get("price_scope"))
    if order_type_upper == "LIMIT" and mark_price > 0 and price_scope > 0:
        lower = mark_price * (Decimal("1") - price_scope)
        upper = mark_price * (Decimal("1") + price_scope)
        if submitted_price < lower or submitted_price > upper:
            raise ValueError("PRICE_OUTSIDE_SCOPE")
    payload = {
        "symbol": metadata["symbol"],
        "client_order_id": client_order_id or f"raydium-{uuid.uuid4().hex[:16]}",
        "side": side.upper(),
        "order_type": order_type_upper,
        "order_quantity": _format_decimal_places(submitted_volume, size_precision),
    }
    if order_type_upper == "LIMIT":
        payload["order_price"] = _format_decimal_places(submitted_price, price_precision)
    if reduce_only:
        payload["reduce_only"] = True
    return payload


def _submit_order(credentials: Dict[str, str], metadata: Dict[str, Any], *, side: str, order_type: str, requested_volume: Decimal, requested_price: Decimal, reduce_only: bool = False, client_order_id: Optional[str] = None) -> Dict[str, Any]:
    payload = _build_order_payload(
        metadata,
        side=side,
        order_type=order_type,
        requested_volume=requested_volume,
        requested_price=requested_price,
        reduce_only=reduce_only,
        client_order_id=client_order_id,
    )
    response = _signed_post(credentials, "/v1/order", payload)
    data = response.get("data") if isinstance(response, dict) else None
    exchange_order_id = None
    if isinstance(data, dict):
        try:
            exchange_order_id = int(str(data.get("order_id") or 0))
        except Exception:
            exchange_order_id = None
    return {
        "payload": payload,
        "submitted_price": str(payload.get("order_price") or "0"),
        "submitted_volume": payload["order_quantity"],
        "exchange_order_id": exchange_order_id,
        "response": response,
    }


def _ladder_distribution_weights(
    order_count: int,
    distribution: str,
) -> List[Decimal]:
    """Delegate weights to shared fixed-sigma mathematics."""
    from ..ladder_math import ladder_distribution_weights

    if order_count <= 0:
        return []

    return ladder_distribution_weights(
        order_count,
        str(distribution or "").strip().lower(),
    )


def _build_ladder_prices(
    start_price: Decimal,
    end_price: Decimal,
    order_count: int,
    price_decimals: int,
    *,
    price_increment: Optional[Decimal] = None,
) -> List[Decimal]:
    """Build in-range prices using the actual exchange increment."""
    from ..ladder_math import build_ladder_prices

    if order_count <= 0:
        return []

    if (
        not isinstance(price_decimals, int)
        or isinstance(price_decimals, bool)
        or price_decimals < 0
    ):
        raise ValueError("INVALID_PRICE_PRECISION")

    tick = (
        Decimal("1").scaleb(-price_decimals)
        if price_increment is None
        else price_increment
    )

    if not tick.is_finite() or tick <= 0:
        raise ValueError("INVALID_PRICE_INCREMENT")

    return build_ladder_prices(
        start_price=start_price,
        end_price=end_price,
        order_count=order_count,
        price_increment=tick,
        rounding="down",
        single_order="midpoint",
        allow_duplicate_prices=True,
    )


def _allocate_ladder_sizes(
    total_volume: Decimal,
    order_count: int,
    size_decimals: int,
    distribution: str,
    *,
    size_increment: Optional[Decimal] = None,
) -> tuple[List[Decimal], Decimal]:
    """Compatibility wrapper for shared volume allocation."""
    from ..ladder_math import allocate_ladder_sizes

    if (
        not isinstance(size_decimals, int)
        or isinstance(size_decimals, bool)
        or size_decimals < 0
    ):
        raise ValueError("INVALID_SIZE_PRECISION")

    increment = (
        Decimal("1").scaleb(-size_decimals)
        if size_increment is None
        else size_increment
    )

    if not increment.is_finite() or increment <= 0:
        raise ValueError("INVALID_SIZE_INCREMENT")

    return allocate_ladder_sizes(
        total_volume=total_volume,
        order_count=order_count,
        increment=increment,
        distribution=distribution,
    )


def _build_raydium_ladder_children(
    *,
    distribution: str,
    order_count: int,
    total_volume: Decimal,
    start_price: Decimal,
    end_price: Decimal,
    size_decimals: int,
    price_decimals: int,
    min_quantity: Optional[Decimal],
    min_notional: Optional[Decimal],
    price_increment: Optional[Decimal] = None,
    size_increment: Optional[Decimal] = None,
) -> tuple[List[Dict[str, Decimal]], Decimal, int]:
    """Construct a complete constraint-aware ladder."""
    from ..ladder_math import (
        compute_futures_ladder,
        validate_ladder_child_math,
    )

    if order_count <= 0:
        raise ValueError("INVALID_ORDER_COUNT")

    if distribution not in {
        "uniform",
        "half_gaussian",
        "gaussian",
    }:
        raise ValueError("UNSUPPORTED_DISTRIBUTION")

    if not all(
        isinstance(value, Decimal)
        and value.is_finite()
        and value > 0
        for value in (
            total_volume,
            start_price,
            end_price,
        )
    ):
        raise ValueError("INVALID_LADDER_REQUEST")

    for precision in (price_decimals, size_decimals):
        if (
            not isinstance(precision, int)
            or isinstance(precision, bool)
            or precision < 0
        ):
            raise ValueError("INVALID_MARKET_PRECISION")

    price_quantum = Decimal("1").scaleb(-price_decimals)
    size_quantum = Decimal("1").scaleb(-size_decimals)

    tick = (
        price_quantum
        if price_increment is None
        else price_increment
    )

    step = (
        size_quantum
        if size_increment is None
        else size_increment
    )

    if not all(
        isinstance(value, Decimal)
        and value.is_finite()
        and value > 0
        for value in (tick, step)
    ):
        raise ValueError("INVALID_MARKET_INCREMENT")

    if tick % price_quantum != 0:
        raise ValueError("PRICE_PRECISION_MISMATCH")

    if step % size_quantum != 0:
        raise ValueError("SIZE_PRECISION_MISMATCH")

    minimum_qty = (
        Decimal("0")
        if min_quantity is None
        else min_quantity
    )

    minimum_notional = (
        Decimal("0")
        if min_notional is None
        else min_notional
    )

    if not all(
        isinstance(value, Decimal)
        and value.is_finite()
        and value >= 0
        for value in (
            minimum_qty,
            minimum_notional,
        )
    ):
        raise ValueError("INVALID_MARKET_MINIMUM")

    minimum_qty = max(step, minimum_qty)

    # This compatibility builder receives endpoints,
    # not the execution side. Preserve their direction.
    calculation_side = (
        "buy" if end_price < start_price else "sell"
    )

    plan = compute_futures_ladder(
        side=calculation_side,
        distribution=distribution,
        start_price=start_price,
        end_price=end_price,
        order_count=order_count,
        total_volume=total_volume,
        instrument={
            "price_increment": tick,
            "size_increment": step,
            "minimum_size": minimum_qty,
            "minimum_notional": minimum_notional,
            "maximum_size": Decimal("0"),
            "price_rounding": "down",
            "single_order": "midpoint",
            "allow_duplicate_prices": True,
        },
    )

    prices = [child.price for child in plan.children]
    sizes = [child.size for child in plan.children]

    if len(prices) != order_count:
        raise ValueError("LADDER_PRICE_COUNT_MISMATCH")

    if len(sizes) != order_count:
        raise ValueError("LADDER_SIZE_COUNT_MISMATCH")

    submitted_volume = sum(sizes, Decimal("0"))

    if submitted_volume > total_volume:
        raise ValueError("LADDER_VOLUME_BUDGET_EXCEEDED")

    children: List[Dict[str, Decimal]] = []

    for price, size in zip(prices, sizes):
        if not min(start_price, end_price) <= price <= max(
            start_price, end_price
        ):
            raise ValueError("LADDER_PRICE_OUTSIDE_RANGE")

        error = validate_ladder_child_math(
            price,
            size,
            price_increment=tick,
            size_increment=step,
            min_qty=minimum_qty,
            min_notional=minimum_notional,
        )

        if error:
            raise ValueError(error)

        # Ensure the unchanged submission path cannot
        # alter a centrally planned price or quantity.

        if _quantize_down(
            price, price_decimals
        ) != price:
            raise ValueError("PRICE_QUANTIZATION_MISMATCH")

        if _quantize_down(
            size, size_decimals
        ) != size:
            raise ValueError("SIZE_QUANTIZATION_MISMATCH")

        if Decimal(_format_decimal_places(
            price, price_decimals
        )) != price:
            raise ValueError("PRICE_WIRE_PRECISION_MISMATCH")

        if Decimal(_format_decimal_places(
            size, size_decimals
        )) != size:
            raise ValueError("SIZE_WIRE_PRECISION_MISMATCH")

        children.append({
            "price": price,
            "size": size,
        })

    return children, submitted_volume, 0


def _raydium_ladder_constraints(metadata):
    """Validate actual catalog constraints before any submission."""

    def decimal_constraint(key, required=False):
        raw = metadata.get(key)

        if raw is None or raw == "":
            if required:
                raise ValueError("MISSING_" + key.upper())

            return Decimal("0")

        try:
            value = Decimal(str(raw))
        except (ArithmeticError, ValueError, TypeError) as exc:
            raise ValueError(
                "INVALID_" + key.upper()
            ) from exc

        if not value.is_finite() or value < 0:
            raise ValueError("INVALID_" + key.upper())

        if required and value <= 0:
            raise ValueError("INVALID_" + key.upper())

        return value

    def precision(key):
        raw = metadata.get(key)

        if raw is None or isinstance(raw, bool):
            raise ValueError("MISSING_" + key.upper())

        value = Decimal(str(raw))

        if (
            not value.is_finite()
            or value < 0
            or value != value.to_integral_value()
        ):
            raise ValueError("INVALID_" + key.upper())

        return int(value)

    # Raw constraints are retained by the metadata resolver
    # so malformed optional minimums cannot become zero.

    raw = metadata.get("_ladder_raw_constraints")

    if raw is not None:
        if not isinstance(raw, dict):
            raise ValueError("INVALID_RAW_MARKET_CONSTRAINTS")

        for key in (
            "quote_tick",
            "base_tick",
            "min_quantity",
            "min_notional",
        ):
            value = raw.get(key)

            if value is None or value == "":
                continue

            parsed = Decimal(str(value))

            if not parsed.is_finite() or parsed < 0:
                raise ValueError("INVALID_RAW_" + key.upper())

            if parsed != decimal_constraint(key):
                raise ValueError("MARKET_CONSTRAINT_MISMATCH")

    return {
        "price_increment": decimal_constraint(
            "quote_tick", required=True
        ),
        "size_increment": decimal_constraint(
            "base_tick", required=True
        ),
        "price_decimals": precision("price_precision"),
        "size_decimals": precision("size_precision"),
        "min_quantity": decimal_constraint("min_quantity"),
        "min_notional": decimal_constraint("min_notional"),
    }


def _verify_raydium_ladder_children(
    orders,
    *,
    metadata,
    side,
    children,
    submitted_ids,
):
    """Verify distinct submitted IDs without reusing an order."""
    if len(submitted_ids) != len(children):
        return False, []

    if len(set(submitted_ids)) != len(children):
        return False, []

    # Verify against the exact exchange IDs returned by
    # submission, not merely a matching price and quantity.

    matched_ids = []

    for child, expected_id in zip(children, submitted_ids):
        matching_rows = []

        for row in orders:
            if not isinstance(row, dict):
                continue

            raw_id = row.get("order_id")

            if raw_id is None:
                raw_id = row.get("orderId")

            try:
                row_id = int(str(raw_id))
            except (TypeError, ValueError):
                continue

            if row_id == expected_id:
                matching_rows.append(row)

        if len(matching_rows) != 1:
            return False, matched_ids

        ok, matched_id = _verify_order(
            matching_rows,
            symbol=metadata["symbol"],
            side=side,
            submitted_price=_format_decimal_places(
                child["price"],
                int(metadata["price_precision"]),
            ),
            submitted_volume=_format_decimal_places(
                child["size"],
                int(metadata["size_precision"]),
            ),
        )

        if not ok or matched_id != expected_id:
            return False, matched_ids

        matched_ids.append(expected_id)

    return True, matched_ids


def _execute_new_order(request: Dict[str, Any]) -> CanonicalResponse:
    account = str(request.get("account") or "").strip()
    credentials = _lookup_credentials(account)
    if credentials is None:
        return make_failure(operation="new_order", exchange=name, account=account, code="ACCOUNT_NOT_FOUND", message="Raydium account is not configured.")
    try:
        symbol = str(_resolve_request_value(request, "symbol") or "").strip().upper()
        side = str(_resolve_request_value(request, "side") or "").strip().lower()
        order_type = str(_resolve_request_value(request, "order_type") or "").strip().lower()
        volume_raw = _resolve_request_value(request, "volume", aliases=["size", "quantity"])
        price_raw = _resolve_request_value(request, "price")
        if not symbol:
            return make_failure(operation="new_order", exchange=name, account=account, code="MISSING_SYMBOL", message="Symbol is required.")
        if side not in {"buy", "sell"}:
            return make_failure(operation="new_order", exchange=name, account=account, code="INVALID_SIDE", message="Side must be buy or sell.")
        if order_type != "limit":
            return make_failure(operation="new_order", exchange=name, account=account, code="INVALID_ORDER_TYPE", message="Only limit orders are supported.")
        requested_volume = _decimal_or_zero(volume_raw)
        requested_price = _decimal_or_zero(price_raw)
        metadata = _resolve_symbol_metadata(symbol)
        submission = _submit_order(credentials, metadata, side=side, order_type=order_type, requested_volume=requested_volume, requested_price=requested_price)
        orders = _fetch_open_orders(credentials)
        verified, verified_order_id = _verify_order(
            orders,
            symbol=metadata["symbol"],
            side=side,
            submitted_price=submission["submitted_price"],
            submitted_volume=submission["submitted_volume"],
        )
        order_result = CanonicalOrderResult(
            symbol=str(metadata.get("display_symbol") or symbol),
            side=side,
            order_type=order_type,
            requested_volume=_decimal_text(requested_volume),
            requested_price=_decimal_text(requested_price),
            submitted_volume=submission["submitted_volume"],
            submitted_price=submission["submitted_price"],
            verified=verified,
            status="success" if verified else "failed",
            exchange_order_id=verified_order_id or submission.get("exchange_order_id"),
        )
        if verified:
            return make_success(operation="new_order", exchange=name, account=credentials["account"], order=order_result)
        return make_failure(operation="new_order", exchange=name, account=credentials["account"], code="VERIFICATION_FAILED", message="Order submission could not be verified.", order=order_result)
    except ValueError as exc:
        code = str(exc) or "INVALID_ORDER_REQUEST"
        return make_failure(operation="new_order", exchange=name, account=account, code=code, message=sanitize_error_message(code.replace("_", " ").title()))
    except Exception as exc:
        return make_failure(operation="new_order", exchange=name, account=account, code="ORDER_SUBMISSION_FAILED", message=sanitize_error_message(str(exc)))



def _submit_ladder_batch(credentials, payloads):
    """Submit once and correlate unique child acknowledgements."""
    response = _signed_post(
        credentials,
        "/v1/batch-order",
        {"orders": payloads},
    )

    data = response.get("data")
    rows = data.get("rows") if isinstance(data, dict) else None

    if response.get("success") is not True or not isinstance(rows, list):
        raise RuntimeError("Unrecognized Orderly batch response")

    expected = {p["client_order_id"] for p in payloads}
    indexed = {}

    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError("Malformed Orderly batch response")

        client_id = row.get("client_order_id")

        if not isinstance(client_id, str) or client_id not in expected:
            raise RuntimeError("Unexpected Orderly batch client ID")

        indexed.setdefault(client_id, []).append(row)

    reports = []

    for payload in payloads:
        client_id = payload["client_order_id"]
        matches = indexed.get(client_id, [])

        report = {
            "client_order_id": client_id,
            "outcome": "uncertain",
        }

        if len(matches) == 1:
            row = matches[0]
            raw_id = row.get("order_id")

            try:
                order_id = int(str(raw_id))
            except (TypeError, ValueError):
                order_id = 0

            error = str(row.get("error_message") or "").strip()
            has_error = error.lower() not in {"", "none"}

            if order_id > 0 and not has_error:
                report.update(
                    outcome="accepted",
                    exchange_order_id=order_id,
                )
            elif order_id <= 0 and has_error:
                report.update(
                    outcome="rejected",
                    reason=sanitize_error_message(error[:500]),
                )

        reports.append(report)

    # A repeated exchange ID cannot acknowledge distinct children.
    ids = [
        r["exchange_order_id"]
        for r in reports
        if r["outcome"] == "accepted"
    ]

    for report in reports:
        if (
            report["outcome"] == "accepted"
            and ids.count(report["exchange_order_id"]) != 1
        ):
            report.pop("exchange_order_id", None)
            report["outcome"] = "uncertain"

    return reports



def _reconcile_raydium_ladder_reports(
    credentials, metadata, side, children, reports
):
    """Read back exact order identities after submission ends."""

    try:
        opens = _fetch_open_orders(credentials)
    except Exception:
        opens = []

    used_ids = {
        int(report["exchange_order_id"])
        for report in reports
        if report.get("outcome") == "accepted"
        and report.get("exchange_order_id")
    }

    lookup_limited = False

    for child, report in zip(children, reports):
        report["verified"] = False

        if report.get("outcome") == "rejected":
            continue

        expected_id = report.get("exchange_order_id")

        if expected_id:
            try:
                verified, _ = _verify_raydium_ladder_children(
                    opens,
                    metadata=metadata,
                    side=side,
                    children=[child],
                    submitted_ids=[expected_id],
                )
            except Exception:
                verified = False

            if verified:
                report["verified"] = True
                continue

        client_id = str(
            report.get("client_order_id") or ""
        )

        if not client_id or lookup_limited:
            continue

        # Exact client ID lookup also finds filled orders.
        # Pace below the documented 10 requests/second.
        time.sleep(0.11)

        try:
            response = _private_get(
                credentials,
                "/v1/client/order/" + client_id,
            )

            row = response.get("data")

            if not isinstance(row, dict):
                continue

            if str(row.get("client_order_id")) != client_id:
                continue

            if _orderly_symbol(
                row.get("symbol")
            ) != _orderly_symbol(metadata["symbol"]):
                continue

            if str(row.get("side") or "").upper() != side.upper():
                continue

            if str(row.get("type") or "").upper() != "LIMIT":
                continue

            if row.get("reduce_only") not in (False, None):
                continue

            if Decimal(str(row["price"])) != child["price"]:
                continue

            if Decimal(str(row["quantity"])) != child["size"]:
                continue

            status = str(row.get("status") or "").upper()

            if status not in {
                "NEW",
                "PARTIAL_FILLED",
                "PARTIALLY_FILLED",
                "FILLED",
            }:
                continue

            oid = int(str(row["order_id"]))

            if oid <= 0:
                continue

            if expected_id and oid != expected_id:
                continue

            if oid in used_ids and oid != expected_id:
                continue

            used_ids.add(oid)

            report.update(
                outcome="accepted",
                exchange_order_id=oid,
                verified=True,
                exchange_status=status,
            )

        except Exception as exc:
            status_code = getattr(
                getattr(exc, "response", None),
                "status_code",
                getattr(exc, "status_code", None),
            )

            if status_code in {401, 403, 429}:
                lookup_limited = True

    return reports


def _execute_native_ladder_batches(
    credentials, metadata, children, *,
    symbol, side, distribution, order_count,
    total_volume, omitted_below_minimum, progress,
):
    from plugins.trade.ladder_progress import emit_progress

    payloads = []

    # Validate every child before sending the first batch.
    for child in children:
        payload = _build_order_payload(
            metadata,
            side=side,
            order_type="limit",
            requested_volume=child["size"],
            requested_price=child["price"],
        )

        payload["symbol"] = _orderly_symbol(payload["symbol"])

        # OpenAPI specifies JSON numbers for batch price and quantity.
        # Reject any conversion that changes the planned decimal value.
        for key in ("order_price", "order_quantity"):
            exact = Decimal(str(payload[key]))
            number = float(exact)
            if not math.isfinite(number) or Decimal(str(number)) != exact:
                raise ValueError("BATCH_NUMERIC_PRECISION_LOSS")
            payload[key] = number

        payloads.append(payload)

    if len({p["client_order_id"] for p in payloads}) != len(payloads):
        raise ValueError("DUPLICATE_CLIENT_ORDER_ID")

    accepted_children = []
    accepted_ids = []
    accepted_volume = Decimal("0")
    batches = []
    rejected = 0
    uncertain = 0
    attempted = 0
    reason = None
    rate_limited = False
    omitted = max(0, order_count - len(children))

    def publish(status):
        try:
            emit_progress(
                progress,
                status=status,
                placed=len(accepted_ids),
                total=order_count,
                planned=len(children),
                omitted=omitted,
                confirmed_volume=_decimal_text(accepted_volume),
            )
        except Exception:
            # Progress is observational only.
            pass

    publish("submitting")

    for start in range(0, len(payloads), RAYDIUM_LADDER_BATCH_SIZE):
        chunk = payloads[start:start + RAYDIUM_LADDER_BATCH_SIZE]
        attempted += len(chunk)

        try:
            reports = _submit_ladder_batch(credentials, chunk)
        except Exception as exc:
            reason = sanitize_error_message(str(exc))

            status_code = (
                getattr(exc, "status_code", None)
                or getattr(
                    getattr(exc, "response", None),
                    "status_code",
                    None,
                )
            )

            rate_limited = (
                status_code == 429
                or "http 429" in reason.lower()
                or "rate limit" in reason.lower()
                or "too many requests" in reason.lower()
            )

            reports = [
                {
                    "client_order_id": p["client_order_id"],
                    "outcome": "uncertain",
                }
                for p in chunk
            ]

        batch_accepted = 0
        batch_rejected = 0
        batch_uncertain = 0

        for offset, report in enumerate(reports):
            outcome = report["outcome"]

            if outcome == "accepted":
                order_id = report["exchange_order_id"]

                if order_id in accepted_ids:
                    outcome = "uncertain"
                    report["outcome"] = "uncertain"
                    report.pop("exchange_order_id", None)
                else:
                    child = children[start + offset]
                    accepted_ids.append(order_id)
                    accepted_children.append(child)
                    accepted_volume += child["size"]
                    batch_accepted += 1

            if outcome == "rejected":
                batch_rejected += 1
                reason = reason or report.get("reason")

            elif outcome == "uncertain":
                batch_uncertain += 1

        rejected += batch_rejected
        uncertain += batch_uncertain

        batches.append({
            "submitted": len(chunk),
            "accepted": batch_accepted,
            "rejected": batch_rejected,
            "uncertain": batch_uncertain,
            "ok": batch_accepted == len(chunk),
            "children": reports,
        })

        publish("submitting")

        # Never replay an ambiguous batch. Continue the
        # distinct remaining children unless rate-limited.
        rate_limited = rate_limited or any(
            "rate limit" in str(row.get("reason") or "").lower()
            or "http 429" in str(row.get("reason") or "").lower()
            or "too many requests" in str(
                row.get("reason") or ""
            ).lower()
            for row in reports
        )

        if rate_limited:
            break

        if start + len(chunk) < len(payloads):
            time.sleep(RAYDIUM_LADDER_BATCH_INTERVAL_SECONDS)

    reports = [
        report
        for batch in batches
        for report in batch["children"]
    ]

    publish("verifying")

    _reconcile_raydium_ladder_reports(
        credentials,
        metadata,
        side,
        children[:attempted],
        reports,
    )

    accepted_ids = []
    accepted_volume = Decimal("0")
    rejected = 0
    uncertain = 0

    for child, report in zip(children, reports):
        if report["outcome"] == "accepted":
            accepted_ids.append(
                report["exchange_order_id"]
            )
            accepted_volume += child["size"]
        elif report["outcome"] == "rejected":
            rejected += 1
        else:
            uncertain += 1

    for batch in batches:
        rows = batch["children"]

        batch["accepted"] = sum(
            r["outcome"] == "accepted" for r in rows
        )

        batch["rejected"] = sum(
            r["outcome"] == "rejected" for r in rows
        )

        batch["uncertain"] = sum(
            r["outcome"] == "uncertain" for r in rows
        )

        batch["ok"] = batch["accepted"] == len(rows)

    verified = bool(reports) and all(
        r.get("verified")
        for r in reports
        if r["outcome"] == "accepted"
    )

    complete = (
        verified
        and len(accepted_ids) == len(children)
        and rejected == 0
        and uncertain == 0
    )

    if complete:
        reason = None

    reason = reason or (
        "Batch outcome uncertain; check exchange orders before retrying."
        if uncertain else
        "One or more batch children were rejected."
        if rejected else
        "Ladder submission could not be verified."
        if not complete else None
    )

    if uncertain and "check exchange orders" not in str(reason).lower():
        reason = (
            f"{reason} Check exchange orders before retrying."
        )

    result = CanonicalLadderResult(
        symbol=str(metadata.get("display_symbol") or symbol),
        side=side,
        distribution=distribution,
        requested_order_count=order_count,
        submitted_order_count=len(accepted_ids),
        requested_volume=_decimal_text(total_volume),
        submitted_volume=_decimal_text(accepted_volume),
        batch_count=len(batches),
        verified=complete,
        partial=not complete and bool(accepted_ids or uncertain),
        status=(
            "success" if complete else
            "partial" if accepted_ids or uncertain else "failed"
        ),
        accepted_child_count=len(accepted_ids),
        omitted_order_count=omitted,
        omitted_below_minimum=omitted_below_minimum,
        rejected_child_count=rejected,
        uncertain_child_count=uncertain,
        rate_limited=rate_limited,
        not_attempted_child_count=order_count - attempted,
        exchange_reason=reason,
        child_order_ids=accepted_ids or None,
        batches=batches,
    )

    if complete:
        return make_success(
            operation="ladder",
            exchange=name,
            account=credentials["account"],
            ladder=result,
        )

    return make_failure(
        operation="ladder",
        exchange=name,
        account=credentials["account"],
        code=(
            "BATCH_OUTCOME_UNCERTAIN" if uncertain else
            "ORDER_SUBMISSION_FAILED" if rejected else
            "VERIFICATION_FAILED"
        ),
        message=reason,
        ladder=result,
    )


def _raydium_ladder_constraint_snapshot(metadata):
    constraints = _raydium_ladder_constraints(metadata)

    tick = constraints["price_increment"]
    lot = constraints["size_increment"]

    price_decimals = constraints["price_decimals"]
    size_decimals = constraints["size_decimals"]

    price_quantum = Decimal("1").scaleb(-price_decimals)
    size_quantum = Decimal("1").scaleb(-size_decimals)

    if tick % price_quantum != 0:
        raise ValueError("PRICE_PRECISION_MISMATCH")

    if lot % size_quantum != 0:
        raise ValueError("SIZE_PRECISION_MISMATCH")

    return {
        "symbol": str(metadata["symbol"]),
        "price_increment": str(tick),
        "size_increment": str(lot),
        "minimum_size": str(max(
            lot, constraints["min_quantity"]
        )),
        "minimum_notional": str(
            constraints["min_notional"]
        ),
        "maximum_size": "0",
        "price_decimals": price_decimals,
        "size_decimals": size_decimals,
        "price_rounding": "down",
        "single_order": "midpoint",
        "allow_duplicate_prices": True,
    }


def ladder_constraints(request):
    account = str(request.get("account") or "").strip()

    if not _lookup_credentials(account):
        raise ValueError("ACCOUNT_NOT_FOUND")

    symbol = str(
        _resolve_request_value(request, "symbol") or ""
    ).strip().upper()

    metadata = _resolve_symbol_metadata(symbol)

    return _raydium_ladder_constraint_snapshot(metadata)


def _execute_ladder(request: Dict[str, Any]) -> CanonicalResponse:
    from plugins.trade.ladder_progress import emit_progress

    progress = request.get("on_progress")
    account = str(request.get("account") or "").strip()
    credentials = _lookup_credentials(account)
    if credentials is None:
        return make_failure(operation="ladder", exchange=name, account=account, code="ACCOUNT_NOT_FOUND", message="Raydium account is not configured.")
    try:
        symbol = str(_resolve_request_value(request, "symbol") or "").strip().upper()
        side = str(_resolve_request_value(request, "side") or "").strip().lower()
        distribution = str(_resolve_request_value(request, "distribution") or "").strip().lower()
        order_count = int(str(_resolve_request_value(request, "order_count") or "0"))
        total_volume = _decimal_or_zero(_resolve_request_value(request, "total_volume", aliases=["volume"]))
        start_price = _decimal_or_zero(_resolve_request_value(request, "start_price"))
        end_price = _decimal_or_zero(_resolve_request_value(request, "end_price"))
        if not symbol:
            return make_failure(operation="ladder", exchange=name, account=account, code="MISSING_SYMBOL", message="Symbol is required.")
        if side not in {"buy", "sell"}:
            return make_failure(operation="ladder", exchange=name, account=account, code="INVALID_SIDE", message="Side must be buy or sell.")
        if order_count <= 0:
            return make_failure(operation="ladder", exchange=name, account=account, code="INVALID_ORDER_COUNT", message="Order count must be positive.")
        if distribution not in {
            "uniform", "half_gaussian", "gaussian"
        }:
            raise ValueError("UNSUPPORTED_DISTRIBUTION")

        if not all(
            value.is_finite() and value > 0
            for value in (total_volume, start_price, end_price)
        ):
            raise ValueError("INVALID_LADDER_REQUEST")

        if order_count > 1:
            if side == "buy" and end_price >= start_price:
                raise ValueError("INVALID_LADDER_DIRECTION")

            if side == "sell" and end_price <= start_price:
                raise ValueError("INVALID_LADDER_DIRECTION")

        metadata = _resolve_symbol_metadata(symbol)

        try:

            from ..ladder_math import confirmed_futures_children

            instrument = _raydium_ladder_constraint_snapshot(metadata)

            routed = dict(request)
            routed.setdefault("exchange", name)
            routed.setdefault("account", account)

            prices, sizes = confirmed_futures_children(
                request.get("confirmed_plan"),
                routed,
                instrument,
            )

            children = []

            for price, size in zip(prices, sizes):
                if (
                    Decimal(_format_decimal_places(
                        price, instrument["price_decimals"]
                    )) != price
                    or Decimal(_format_decimal_places(
                        size, instrument["size_decimals"]
                    )) != size
                ):
                    raise ValueError("RAYDIUM_WIRE_PRECISION_MISMATCH")

                children.append({
                    "price": price,
                    "size": size,
                })

            submitted_volume = sum(sizes, Decimal("0"))
            omitted_below_minimum = 0
        except (ValueError, ArithmeticError, TypeError) as exc:
            return make_failure(
                operation="ladder",
                exchange=name,
                account=account,
                code="LADDER_PREFLIGHT_FAILED",
                message=sanitize_error_message(str(exc)),
            )
        tuning = _combined_env("RAYDIUM_")
        submission_mode = str(
            request.get("submission_mode")
            or tuning.get("RAYDIUM_LADDER_SUBMISSION_MODE")
            or "batch"
        ).strip().lower()

        if submission_mode not in {"batch", "sequential"}:
            raise ValueError("INVALID_SUBMISSION_MODE")

        if submission_mode == "batch" and len(children) > 1:
            return _execute_native_ladder_batches(
                credentials, metadata, children,
                symbol=symbol,
                side=side,
                distribution=distribution,
                order_count=order_count,
                total_volume=total_volume,
                omitted_below_minimum=omitted_below_minimum,
                progress=progress,
            )

        from uuid import uuid4

        reports = []
        batches = []
        known_ids = set()
        rate_limited = False
        accepted = 0
        accepted_volume = Decimal("0")

        for child in children:
            client_id = "ld-" + uuid4().hex

            report = {
                "client_order_id": client_id,
                "outcome": "uncertain",
            }

            try:
                submission = _submit_order(
                    credentials,
                    metadata,
                    side=side,
                    order_type="limit",
                    requested_volume=child["size"],
                    requested_price=child["price"],
                    client_order_id=client_id,
                )

                oid = int(
                    submission.get("exchange_order_id") or 0
                )

                if oid > 0 and oid not in known_ids:
                    known_ids.add(oid)
                    report.update(
                        outcome="accepted",
                        exchange_order_id=oid,
                    )
                    accepted += 1
                    accepted_volume += child["size"]

            except Exception as exc:
                reason = sanitize_error_message(str(exc))
                report["reason"] = reason

                status_code = getattr(
                    getattr(exc, "response", None),
                    "status_code",
                    getattr(exc, "status_code", None),
                )

                rate_limited = (
                    status_code in {401, 403, 418, 429}
                    or "rate limit" in reason.lower()
                    or "http 429" in reason.lower()
                    or "too many requests" in reason.lower()
                )

            reports.append(report)

            try:
                emit_progress(
                    progress,
                    status="submitting",
                    placed=accepted,
                    total=order_count,
                    confirmed_volume=_decimal_text(
                        accepted_volume
                    ),
                )
            except Exception:
                pass

            if rate_limited:
                break

        try:
            emit_progress(
                progress,
                status="verifying",
                placed=accepted,
                total=order_count,
            )
        except Exception:
            pass

        _reconcile_raydium_ladder_reports(
            credentials,
            metadata,
            side,
            children[:len(reports)],
            reports,
        )

        accepted_ids = []
        accepted_volume = Decimal("0")

        for child, report in zip(children, reports):
            ok = report["outcome"] == "accepted"

            if ok:
                accepted_ids.append(
                    report["exchange_order_id"]
                )
                accepted_volume += child["size"]

            batches.append({
                "submitted": 1,
                "accepted": int(ok),
                "ok": ok,
                "children": [report],
            })

        accepted = len(accepted_ids)

        rejected = sum(
            r["outcome"] == "rejected" for r in reports
        )

        uncertain = sum(
            r["outcome"] == "uncertain" for r in reports
        )

        verified = (
            accepted == len(children)
            and all(r.get("verified") for r in reports)
        )

        result = CanonicalLadderResult(
            symbol=str(metadata.get("display_symbol") or symbol),
            side=side,
            distribution=distribution,
            requested_order_count=order_count,
            submitted_order_count=accepted,
            requested_volume=_decimal_text(total_volume),
            submitted_volume=_decimal_text(accepted_volume),
            batch_count=len(batches),
            verified=verified,
            partial=not verified and bool(
                accepted or uncertain
            ),
            status=(
                "success" if verified else
                "partial" if accepted else
                "uncertain" if uncertain else
                "failed"
            ),
            accepted_child_count=accepted,
            rejected_child_count=rejected,
            uncertain_child_count=uncertain,
            not_attempted_child_count=max(
                0, len(children) - len(reports)
            ),
            omitted_order_count=max(
                0, order_count - len(children)
            ),
            omitted_below_minimum=omitted_below_minimum,
            child_order_ids=accepted_ids or None,
            batches=batches,
            rate_limited=rate_limited,
        )

        if verified:
            return make_success(
                operation="ladder",
                exchange=name,
                account=credentials["account"],
                ladder=result,
            )

        return make_failure(
            operation="ladder",
            exchange=name,
            account=credentials["account"],
            code=(
                "BATCH_OUTCOME_UNCERTAIN"
                if uncertain
                else "VERIFICATION_FAILED"
            ),
            message=(
                "Ladder incomplete. Review existing "
                "orders and fills before retrying."
            ),
            ladder=result,
        )
    except ValueError as exc:
        code = str(exc) or "INVALID_LADDER_REQUEST"
        return make_failure(operation="ladder", exchange=name, account=account, code=code, message=sanitize_error_message(code.replace("_", " ").title()))
    except Exception as exc:
        return make_failure(operation="ladder", exchange=name, account=account, code="LADDER_SUBMISSION_FAILED", message=sanitize_error_message(str(exc)))


def _positions_management(account: str) -> CanonicalResponse:
    credentials = _lookup_credentials(account)
    if credentials is None:
        return make_failure(operation="positions_management", exchange=name, account=account, code="ACCOUNT_NOT_FOUND", message="Raydium account is not configured.")
    try:
        positions_payload = _private_get(credentials, "/v1/positions")
        orders_rows = _fetch_open_orders(credentials)
        algo_orders = _fetch_algo_orders(credentials)
        positions_rows = ((positions_payload.get("data") or {}).get("rows") if isinstance(positions_payload, dict) else None)
        symbols: List[str] = []
        if isinstance(positions_rows, list):
            symbols.extend(str(row.get("symbol") or "") for row in positions_rows if isinstance(row, dict))
        symbols.extend(str(row.get("symbol") or "") for row in orders_rows if isinstance(row, dict))
        positions = _normalize_positions(positions_rows, symbol_rules=_fetch_symbol_rules(symbols))
        positions = _overlay_position_protection(positions, algo_orders)
        return make_success(operation="positions_management", exchange=name, account=credentials["account"], positions=positions)
    except Exception as exc:
        return make_failure(operation="positions_management", exchange=name, account=account, code="RAYDIUM_ERROR", message=sanitize_error_message(str(exc)))


def _execute_set_tp_sl(request: Dict[str, Any], *, kind: str) -> CanonicalResponse:
    operation = "set_tp" if kind == "tp" else "set_sl"
    account = str(request.get("account") or "").strip()
    credentials = _lookup_credentials(account)
    if credentials is None:
        return make_failure(operation=operation, exchange=name, account=account, code="ACCOUNT_NOT_FOUND", message="Raydium account is not configured.")
    symbol = str(request.get("symbol") or "").strip().upper()
    if not symbol:
        return make_failure(operation=operation, exchange=name, account=account, code="MISSING_SYMBOL", message="Symbol is required.")
    try:
        metadata = _raydium_resolve_canonical(symbol)
    except RuntimeError:
        return make_failure(operation=operation, exchange=name, account=credentials["account"],
                            code="INSTRUMENT_NOT_FOUND",
                            message=f"Raydium instrument '{symbol}' is not available.")
    orderly_symbol = str(metadata.get("symbol") or "")
    display_symbol = str(metadata.get("display_symbol") or symbol)
    price = _decimal_or_zero(request.get("price"))
    try:
        positions_payload = _private_get(credentials, "/v1/positions")
        positions_rows = ((positions_payload.get("data") or {}).get("rows") if isinstance(positions_payload, dict) else None)
        symbol_rules = _fetch_symbol_rules([orderly_symbol])
        positions = _normalize_positions(positions_rows, symbol_rules=symbol_rules)
        position = _raydium_match_position(positions, metadata)
    except Exception as exc:
        return make_failure(operation=operation, exchange=name, account=account,
                            code="POSITIONS_UNAVAILABLE",
                            message=sanitize_error_message(str(exc)),
                            position_action=_position_action_result(operation=operation, symbol=display_symbol, verified=False, removed=False, status="failed"))
    if position is None:
        return make_failure(operation=operation, exchange=name, account=credentials["account"], code="POSITION_NOT_FOUND", message="Open position was not found.")
    closing_side = "SELL" if position.side == "long" else "BUY"
    try:
        algo_orders = _fetch_algo_orders(credentials, orderly_symbol)
    except Exception:
        algo_orders = []
    protection = _extract_protection_from_algo_orders(algo_orders, orderly_symbol, closing_side)
    current_orders = protection[kind]
    if price == 0:
        if not current_orders:
            return make_success(
                operation=operation,
                exchange=name,
                account=credentials["account"],
                position_action=_position_action_result(operation=operation, symbol=display_symbol, verified=True, removed=False, current_side=position.side, current_size=position.size, message=f"No {'Take Profit' if kind == 'tp' else 'Stop Loss'} was set."),
            )
        target = current_orders[0]
        target_id = int(str(target.get("algo_order_id") or 0))
        try:
            _signed_delete(credentials, "/v1/algo/order", {"order_id": target_id, "symbol": orderly_symbol})
            after = _fetch_algo_orders(credentials, orderly_symbol)
            after_state = _extract_protection_from_algo_orders(after, orderly_symbol, closing_side)
            removed = not after_state[kind]
            action = _position_action_result(operation=operation, symbol=display_symbol, verified=removed, removed=True, exchange_order_id=target_id, current_side=position.side, current_size=position.size, status="success" if removed else "failed", message=f"{'Take Profit' if kind == 'tp' else 'Stop Loss'} removed." if removed else None)
            if removed:
                return make_success(operation=operation, exchange=name, account=credentials["account"], position_action=action)
            return make_failure(operation=operation, exchange=name, account=credentials["account"], code="VERIFICATION_FAILED", message="Protection removal could not be verified.", position_action=action)
        except Exception as exc:
            return make_failure(operation=operation, exchange=name, account=account, code=f"{'TP' if kind == 'tp' else 'SL'}_REMOVAL_FAILED", message=sanitize_error_message(str(exc)), position_action=_position_action_result(operation=operation, symbol=display_symbol, verified=False, removed=True, status="failed", current_side=position.side, current_size=position.size))
    existing_tp_price = _decimal_or_zero(current_orders[0].get("trigger_price")) if current_orders else Decimal("0")
    sibling_kind = "sl" if kind == "tp" else "tp"
    sibling_orders = protection[sibling_kind]
    existing_sibling_price = _decimal_or_zero(sibling_orders[0].get("trigger_price")) if sibling_orders else Decimal("0")
    desired_tp_price = price if kind == "tp" else existing_sibling_price
    desired_sl_price = price if kind == "sl" else existing_sibling_price
    existing_root_ids = []
    for item in protection.get("tp", []) + protection.get("sl", []):
        try:
            root_id = int(str(item.get("algo_order_id") or 0))
        except Exception:
            root_id = 0
        if root_id > 0 and root_id not in existing_root_ids:
            existing_root_ids.append(root_id)
    for root_id in existing_root_ids:
        try:
            _signed_delete(credentials, "/v1/algo/order", {"order_id": root_id, "symbol": orderly_symbol})
        except Exception:
            pass
    payload = _build_tp_sl_algo_payload(symbol=orderly_symbol, side=closing_side, tp_price=desired_tp_price, sl_price=desired_sl_price, metadata=metadata)
    if not payload["child_orders"]:
        return make_failure(operation=operation, exchange=name, account=account, code="INVALID_PROTECTION_REQUEST", message="No TP/SL child orders were available to submit.", position_action=_position_action_result(operation=operation, symbol=display_symbol, verified=False, removed=False, price=_decimal_text(price), status="failed", current_side=position.side, current_size=position.size))
    try:
        response = _signed_post(credentials, "/v1/algo/order", payload)
        data = response.get("data") if isinstance(response, dict) else None
        exchange_order_id = None
        if isinstance(data, dict):
            try:
                exchange_order_id = int(str(data.get("algo_order_id") or data.get("order_id") or 0))
            except Exception:
                exchange_order_id = None
        after = _fetch_algo_orders(credentials, orderly_symbol)
        after_state = _extract_protection_from_algo_orders(after, orderly_symbol, closing_side)
        verified_orders = after_state[kind]
        target_price = _format_decimal_places(_quantize_down(price, int(metadata.get("price_precision") or 0)), int(metadata.get("price_precision") or 0))
        verified = any(_decimal_text(item.get("trigger_price")) == _decimal_text(target_price) for item in verified_orders)
        action = _position_action_result(operation=operation, symbol=display_symbol, verified=verified, removed=False, price=target_price, exchange_order_id=exchange_order_id, current_side=position.side, current_size=position.size, status="success" if verified else "failed")
        if verified:
            return make_success(operation=operation, exchange=name, account=credentials["account"], position_action=action)
        return make_failure(operation=operation, exchange=name, account=credentials["account"], code="VERIFICATION_FAILED", message="Protection submission could not be verified.", position_action=action)
    except Exception as exc:
        return make_failure(operation=operation, exchange=name, account=account, code=f"{'TP' if kind == 'tp' else 'SL'}_SUBMISSION_FAILED", message=sanitize_error_message(str(exc)), position_action=_position_action_result(operation=operation, symbol=display_symbol, verified=False, removed=False, price=_decimal_text(price), status="failed", current_side=position.side, current_size=position.size))


def _raydium_resolve_canonical(symbol: Any) -> Dict[str, Any]:
    """Resolve a caller symbol to the Raydium/Orderly canonical metadata.

    Returns a dict with ``symbol`` (Orderly ``PERP_…``), ``display_symbol``
    (display name, e.g. ``SOL``), and ``price_precision`` /
    ``size_precision`` fields the rest of the agent expects. Raises
    ``RuntimeError("INSTRUMENT_NOT_FOUND")`` when the venue's public
    metadata lookup fails — callers map that to ``INSTRUMENT_NOT_FOUND``
    or to their own explicit error code.
    """
    metadata = _resolve_symbol_metadata(symbol)
    orderly_symbol = str(metadata.get("symbol") or "")
    if not orderly_symbol:
        raise RuntimeError("INSTRUMENT_NOT_FOUND")
    return metadata


def _raydium_match_position(positions: List[Any], metadata: Dict[str, Any]) -> Optional[Any]:
    """Find a position whose Orderly or display symbol matches the resolved market.

    Venue rows may carry either the Orderly ``PERP_*_USDC`` symbol or the
    user-facing display; both must match. The position list is the same
    shape ``_normalize_positions`` emits (CanonicalPosition).
    """
    orderly_symbol = str(metadata.get("symbol") or "")
    display_symbol = str(metadata.get("display_symbol") or "")
    for position in positions or []:
        sym = getattr(position, "symbol", None) or ""
        if sym == orderly_symbol or sym == display_symbol:
            return position
    return None


def _execute_close_position(request: Dict[str, Any]) -> CanonicalResponse:
    account = str(request.get("account") or "").strip()
    credentials = _lookup_credentials(account)
    if credentials is None:
        return make_failure(operation="close_position", exchange=name, account=account, code="ACCOUNT_NOT_FOUND", message="Raydium account is not configured.")
    symbol = str(request.get("symbol") or "").strip().upper()
    if not symbol:
        return make_failure(operation="close_position", exchange=name, account=account, code="MISSING_SYMBOL", message="Symbol is required.")
    try:
        metadata = _raydium_resolve_canonical(symbol)
    except RuntimeError:
        return make_failure(operation="close_position", exchange=name, account=credentials["account"],
                            code="INSTRUMENT_NOT_FOUND",
                            message=f"Raydium instrument '{symbol}' is not available.")
    try:
        positions_payload = _private_get(credentials, "/v1/positions")
        positions_rows = ((positions_payload.get("data") or {}).get("rows") if isinstance(positions_payload, dict) else None)
        symbol_rules = _fetch_symbol_rules([metadata["symbol"]])
        positions = _normalize_positions(positions_rows, symbol_rules=symbol_rules)
        position = _raydium_match_position(positions, metadata)
        if position is None:
            return make_failure(operation="close_position", exchange=name, account=credentials["account"], code="POSITION_NOT_FOUND", message="Open position was not found.")
        side = "sell" if position.side == "long" else "buy"
        submission = _submit_order(credentials, metadata, side=side, order_type="market", requested_volume=_decimal_or_zero(position.size), requested_price=Decimal("1"), reduce_only=True)
        verified = _raydium_match_position(_normalize_positions(_private_get(credentials, "/v1/positions").get("data", {}).get("rows") if isinstance(_private_get(credentials, "/v1/positions"), dict) else None, symbol_rules=symbol_rules), metadata) is None
        action = _position_action_result(operation="close_position", symbol=str(metadata.get("display_symbol") or symbol), verified=verified, removed=True, exchange_order_id=submission.get("exchange_order_id"), current_side=position.side, current_size=position.size, status="success" if verified else "failed")
        if verified:
            return make_success(operation="close_position", exchange=name, account=credentials["account"], position_action=action)
        return make_failure(operation="close_position", exchange=name, account=credentials["account"], code="VERIFICATION_FAILED", message="Close position could not be verified.", position_action=action)
    except Exception as exc:
        return make_failure(operation="close_position", exchange=name, account=account, code="CLOSE_POSITION_FAILED", message=sanitize_error_message(str(exc)))


def _execute_cancel_order_group(request: Dict[str, Any]) -> CanonicalResponse:
    account = str(request.get("account") or "").strip()
    credentials = _lookup_credentials(account)
    if credentials is None:
        return make_failure(operation="cancel_order_group", exchange=name, account=account, code="ACCOUNT_NOT_FOUND", message="Raydium account is not configured.")
    symbol = str(request.get("symbol") or "").strip().upper()
    side = str(request.get("side") or "").strip().lower()
    if not symbol:
        return make_failure(operation="cancel_order_group", exchange=name, account=account, code="MISSING_SYMBOL", message="Symbol is required.")
    if side not in {"buy", "sell"}:
        return make_failure(operation="cancel_order_group", exchange=name, account=account, code="INVALID_SIDE", message="Side must be buy or sell.")
    try:
        metadata = _raydium_resolve_canonical(symbol)
    except RuntimeError:
        return make_failure(operation="cancel_order_group", exchange=name, account=credentials["account"],
                            code="INSTRUMENT_NOT_FOUND",
                            message=f"Raydium instrument '{symbol}' is not available.")
    target_symbol = str(metadata.get("symbol") or "")
    display_symbol = str(metadata.get("display_symbol") or symbol)
    try:
        before = _fetch_open_orders(credentials)
        targets = [row for row in before if isinstance(row, dict) and _orderly_symbol(row.get("symbol")) == target_symbol and str(row.get("side") or "").strip().upper() == side.upper()]
        if not targets:
            cancel_group = CanonicalCancelGroupResult(symbol=display_symbol, side=side, targeted_order_count=0, cancelled_order_count=0, confirmed_absent_count=0, remaining_target_count=0, verified=True, partial=False, status="success", batch_count=0)
            return make_success(operation="cancel_order_group", exchange=name, account=credentials["account"], cancel_group=cancel_group)
        cancelled = 0
        batches: List[Dict[str, Any]] = []
        for row in targets:
            order_id = int(str(row.get("order_id") or 0))
            client_order_id = str(row.get("client_order_id") or "").strip()
            try:
                if client_order_id:
                    _signed_delete(credentials, "/v1/client/order", {"client_order_id": client_order_id, "symbol": target_symbol})
                else:
                    _signed_delete(credentials, "/v1/order", {"order_id": order_id, "symbol": target_symbol})
                cancelled += 1
                batches.append({"submitted": 1, "accepted": 1, "ok": True})
            except Exception as exc:
                fallback_exc = None
                if client_order_id and order_id > 0:
                    try:
                        _signed_delete(credentials, "/v1/order", {"order_id": order_id, "symbol": target_symbol})
                        cancelled += 1
                        batches.append({"submitted": 1, "accepted": 1, "ok": True, "fallback_from_client_order_id": True})
                        continue
                    except Exception as inner_exc:
                        fallback_exc = inner_exc
                try:
                    latest = _fetch_open_orders(credentials)
                except Exception:
                    latest = []
                still_present = False
                for latest_row in latest:
                    if not isinstance(latest_row, dict):
                        continue
                    if _orderly_symbol(latest_row.get("symbol")) != target_symbol:
                        continue
                    if str(latest_row.get("side") or "").strip().upper() != side.upper():
                        continue
                    latest_order_id = str(latest_row.get("order_id") or "").strip()
                    latest_client_order_id = str(latest_row.get("client_order_id") or "").strip()
                    if latest_order_id == str(order_id) or (client_order_id and latest_client_order_id == client_order_id):
                        still_present = True
                        break
                if not still_present:
                    cancelled += 1
                    batches.append({"submitted": 1, "accepted": 1, "ok": True, "verified_after_error": True, "fallback_from_client_order_id": bool(client_order_id)})
                    continue
                reason_text = sanitize_error_message(str(fallback_exc or exc))
                batches.append({"submitted": 1, "accepted": 0, "ok": False, "reason": reason_text})
                cancel_group = CanonicalCancelGroupResult(symbol=display_symbol, side=side, targeted_order_count=len(targets), cancelled_order_count=cancelled, confirmed_absent_count=0, remaining_target_count=len(targets) - cancelled, verified=False, partial=cancelled > 0, status="partial" if cancelled > 0 else "failed", batch_count=len(batches), batches=batches)
                return make_failure(operation="cancel_order_group", exchange=name, account=credentials["account"], code="CANCEL_FAILED", message=reason_text, cancel_group=cancel_group)
        after = _fetch_open_orders(credentials)
        remaining = [row for row in after if isinstance(row, dict) and _orderly_symbol(row.get("symbol")) == target_symbol and str(row.get("side") or "").strip().upper() == side.upper()]
        confirmed_absent = len(targets) - len(remaining)
        verified = len(remaining) == 0
        cancel_group = CanonicalCancelGroupResult(symbol=display_symbol, side=side, targeted_order_count=len(targets), cancelled_order_count=cancelled, confirmed_absent_count=confirmed_absent, remaining_target_count=len(remaining), verified=verified, partial=not verified, status="success" if verified else "partial", batch_count=len(batches), batches=batches)
        if verified:
            return make_success(operation="cancel_order_group", exchange=name, account=credentials["account"], cancel_group=cancel_group)
        return make_failure(operation="cancel_order_group", exchange=name, account=credentials["account"], code="VERIFICATION_FAILED", message="Cancellation could not be verified.", cancel_group=cancel_group)
    except Exception as exc:
        return make_failure(operation="cancel_order_group", exchange=name, account=account, code="CANCEL_FAILED", message=sanitize_error_message(str(exc)))


def _raydium_resolve_instrument(account: str, request: Dict[str, Any]) -> CanonicalResponse:
    requested = str(request.get("symbol") or "").strip()
    if not requested:
        return make_failure(operation="resolve_instrument", exchange=name, account=account,
                            code="MISSING_SYMBOL", message="Symbol is required.")
    credentials = _lookup_credentials(account)
    if credentials is None:
        return make_failure(operation="resolve_instrument", exchange=name, account=account,
                            code="ACCOUNT_NOT_FOUND", message="Raydium account is not configured.")
    try:
        metadata = _resolve_symbol_metadata(requested)
    except Exception as exc:
        # Unproven aliases like SOL-USDC, SOL_USDC, SOLUSDC do not exist
        # in the live Raydium/Orderly catalog and the public lookup fails.
        # Surface this as INSTRUMENT_NOT_FOUND so unknown / unsupported
        # aliases never collapse into a "no order" success.
        return make_failure(operation="resolve_instrument", exchange=name, account=credentials["account"],
                            code="INSTRUMENT_NOT_FOUND",
                            message=f"Raydium instrument '{requested}' is not available.")
    orderly_symbol = str(metadata.get("symbol") or "")
    if not orderly_symbol:
        return make_failure(operation="resolve_instrument", exchange=name, account=credentials["account"],
                            code="INSTRUMENT_NOT_FOUND",
                            message=f"Raydium instrument '{requested}' is not available.")
    display_symbol = str(metadata.get("display_symbol") or _symbol_from_orderly(orderly_symbol))
    price_tick = metadata.get("quote_tick")
    size_tick = metadata.get("base_tick")
    if not isinstance(price_tick, Decimal) or price_tick <= 0:
        pp = int(metadata.get("price_precision") or 0)
        price_tick = Decimal(1).scaleb(-pp) if pp > 0 else None
    if not isinstance(size_tick, Decimal) or size_tick <= 0:
        sp = int(metadata.get("size_precision") or 0)
        size_tick = Decimal(1).scaleb(-sp) if sp > 0 else None
    instrument = CanonicalInstrument(
        requested_symbol=requested,
        symbol=orderly_symbol,
        display_name=display_symbol,
        price_increment=_decimal_text(price_tick) if price_tick and price_tick > 0 else None,
        size_increment=_decimal_text(size_tick) if size_tick and size_tick > 0 else None,
        minimum_size=str(metadata.get("min_quantity") or "") or None,
    )
    return make_success(
        operation="resolve_instrument",
        exchange=name,
        account=credentials["account"],
        instrument=instrument,
        data={
            "native_symbol": orderly_symbol,
            "min_notional": _decimal_text(metadata.get("min_notional")) if metadata.get("min_notional") else None,
            "quote_currency": metadata.get("quote_currency") or "USDC",
            "base_currency": metadata.get("base_currency") or display_symbol,
            "mark_price": _decimal_text(metadata.get("mark_price")) if metadata.get("mark_price") else None,
        },
    )



def _raydium_list_instruments(account: str, request: Dict[str, Any]) -> CanonicalResponse:
    """Enumerate Orderly public futures markets used by Raydium Trade API."""
    if not account:
        return make_failure(
            operation="list_instruments",
            exchange=name,
            account="",
            code="MISSING_ACCOUNT",
            message="Account is required.",
        )
    try:
        payload = _public_get("/v1/public/info")
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="list_instruments",
            exchange=name,
            account=account,
            code="CATALOG_UNAVAILABLE",
            message=sanitize_error_message(str(exc)),
        )
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = []
    if isinstance(data, dict):
        rows = data.get("rows") or []
    elif isinstance(data, list):
        rows = data
    if not isinstance(rows, list):
        return make_failure(
            operation="list_instruments",
            exchange=name,
            account=account,
            code="CATALOG_UNAVAILABLE",
            message="Orderly public info missing rows.",
        )
    # Optional futures prices map
    mark_by = {}
    try:
        fut = _public_get("/v1/public/futures")
        fdata = fut.get("data") if isinstance(fut, dict) else None
        frows = []
        if isinstance(fdata, dict):
            frows = fdata.get("rows") or []
        elif isinstance(fdata, list):
            frows = fdata
        for row in frows or []:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").strip()
            if not sym:
                continue
            mp = row.get("mark_price")
            if mp is None:
                mp = row.get("markPrice")
            if mp is None:
                mp = row.get("index_price") or row.get("indexPrice")
            if mp is not None:
                mark_by[sym] = mp
    except Exception:  # noqa: BLE001
        pass
    instruments: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        orderly_symbol = str(row.get("symbol") or "").strip()
        if not orderly_symbol:
            continue
        display = str(row.get("display_symbol_name") or _symbol_from_orderly(orderly_symbol) or orderly_symbol).strip()
        entry: Dict[str, Any] = {
            "instrument": orderly_symbol,
            "display_name": display,
            "base": display,
            "market_type": "perp",
        }
        mp = mark_by.get(orderly_symbol)
        if mp is not None:
            try:
                d = Decimal(str(mp))
                if d.is_finite() and d > 0:
                    entry["price"] = format(d.normalize(), "f")
            except Exception:  # noqa: BLE001
                pass
        instruments.append(entry)
    return make_success(
        operation="list_instruments",
        exchange=name,
        account=account,
        data={"instruments": instruments},
    )


def _raydium_market_price(account: str, request: Dict[str, Any]) -> CanonicalResponse:
    requested = str(request.get("symbol") or request.get("requested_symbol") or "").strip()
    if not requested:
        return make_failure(
            operation="market_price",
            exchange=name,
            account=account or "",
            code="MISSING_SYMBOL",
            message="Symbol is required.",
        )
    try:
        meta = _resolve_symbol_metadata(requested)
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="market_price",
            exchange=name,
            account=account or "",
            code="INSTRUMENT_NOT_FOUND",
            message=sanitize_error_message(str(exc)) or f"Instrument not found: {requested}",
        )
    native = str(meta.get("symbol") or "").strip()
    mark = meta.get("mark_price")
    try:
        d = Decimal(str(mark))
    except Exception:  # noqa: BLE001
        d = Decimal("0")
    if d <= 0:
        return make_failure(
            operation="market_price",
            exchange=name,
            account=account or "",
            code="PRICE_UNAVAILABLE",
            message=f"Price unavailable for {requested}",
        )
    text = format(d.normalize(), "f")
    display = str(meta.get("display_symbol") or native)
    return make_success(
        operation="market_price",
        exchange=name,
        account=account or "",
        instrument=CanonicalInstrument(
            requested_symbol=requested,
            symbol=native,
            display_name=display,
        ),
        market_price=CanonicalMarketPrice(
            requested_symbol=requested,
            market=native,
            mark_price=text,
            price=text,
        ),
    )



def execute(request: Dict[str, Any]) -> CanonicalResponse:
    operation = str(request.get("operation") or "").strip().lower()
    account = str(request.get("account") or "").strip()
    if operation == "balance":
        return _balance(account)
    if operation == "positions_orders":
        return _positions_orders(account)
    if operation == "new_order":
        return _execute_new_order(request)
    if operation == "ladder":
        return _execute_ladder(request)
    if operation == "positions_management":
        return _positions_management(account)
    if operation == "set_tp":
        return _execute_set_tp_sl(request, kind="tp")
    if operation == "set_sl":
        return _execute_set_tp_sl(request, kind="sl")
    if operation == "close_position":
        return _execute_close_position(request)
    if operation == "cancel_order_group":
        return _execute_cancel_order_group(request)
    if operation == "resolve_instrument":
        return _raydium_resolve_instrument(account, request)
    if operation == "list_instruments":
        return _raydium_list_instruments(account, request)
    if operation == "get_tickers":
        return _execute_get_tickers(account, request)
    if operation == "market_price":
        return _raydium_market_price(account, request)
    if operation == "candles":
        return handle_candles_operation(name, account, request)
    return make_failure(
        operation=operation or "unknown",
        exchange=name,
        account=account,
        code="NOT_IMPLEMENTED",
        message=f"Raydium does not support operation '{operation}' yet.",
    )


# ---------------------------------------------------------------------------
# Canonical ``get_tickers`` (Batch 3)
# ---------------------------------------------------------------------------
#
# Raydium (Orderly) exposes its full perp catalog via ``/v1/public/info``
# and its bulk dynamic data via ``/v1/public/futures``. ``list_instruments``
# already composes both; ``get_tickers`` reuses the same join key
# (the venue-native Orderly symbol like ``PERP_BTC_USDC``) so identity
# cannot drift between the catalog and the canonical ticker snapshot.
#
# Field mapping (verified by code-evidence + single bulk probe):
#   /v1/public/info: symbol, display_symbol_name, quote_tick, base_tick,
#                    base_min, min_notional, price_scope
#   /v1/public/futures: mark_price, index_price, last_funding_rate,
#                       open_interest, 24h_open/close/high/low/volume/amount
#
# Semantics:
#   * 24h_amount → quote/USDC volume → turnover_24h (also mapped to
#     volume_24h_quote because the canonical contract treats them as
#     aliases). NOT fabricated from base volume.
#   * 24h_volume → base-asset volume → volume_24h_base (surfaced but
#     never used for WebTrade2 ranking).
#   * change_24h_pct is derived from the venue-provided 24h_open and
#     24h_close anchor prices — a direct arithmetic on real venue data,
#     not a fabrication from a current snapshot.
#   * Zero / blank values map to ``None`` so WebTrade2 renders "—"
#     rather than "0".
#   * Orderly does not publish a per-market current funding rate as a
#     raw decimal field — the funding_* values in /v1/public/info are
#     config (clamp/multiplier). ``funding_rate`` is therefore populated
#     from ``last_funding_rate`` in /v1/public/futures, which is the
#     venue-published last-settled funding rate.


def _raydium_decimal_or_none(value: Any) -> Optional["Decimal"]:
    from decimal import Decimal as _Decimal
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return _Decimal(text)
    except Exception:  # noqa: BLE001
        return None


def _raydium_decimal_text(value: Any) -> Optional[str]:
    decimal_value = _raydium_decimal_or_none(value)
    if decimal_value is None or decimal_value <= 0:
        return None
    rendered = format(decimal_value.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".") or "0"
    return rendered


def _raydium_first_present(*values: Any) -> Any:
    for value in values:
        if value is not None and str(value).strip() != "":
            return value
    return None


def _raydium_filter_symbols(symbols: Any) -> List[str]:
    if symbols in (None, ""):
        return []
    if isinstance(symbols, (str, bytes)):
        raw_items = [symbols]
    else:
        try:
            raw_items = list(symbols)
        except TypeError:
            raw_items = [symbols]
    out: List[str] = []
    for item in raw_items:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def _execute_get_tickers(account: str, request: Dict[str, Any]) -> CanonicalResponse:
    """Bulk canonical ticker snapshot for Raydium (Orderly).

    Two upstream calls per invocation, identical to ``_raydium_list_instruments``:

    * ``/v1/public/info``     — catalog + ticks + minimums + min_notional.
    * ``/v1/public/futures``  — mark / index / funding / OI / 24h metrics.

    Join key is the native Orderly ``symbol`` (e.g. ``PERP_BTC_USDC``);
    no per-symbol fan-out, no per-symbol ``/v1/public/info/{symbol}`` calls.
    """
    try:
        info_payload = _public_get("/v1/public/info")
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="get_tickers",
            exchange=name,
            account=account or "",
            code="MARKETS_READ_FAILED",
            message=sanitize_error_message(str(exc)),
        )
    info_data = info_payload.get("data") if isinstance(info_payload, dict) else None
    info_rows: List[Dict[str, Any]] = []
    if isinstance(info_data, dict):
        raw_rows = info_data.get("rows") or []
        if isinstance(raw_rows, list):
            info_rows = [r for r in raw_rows if isinstance(r, dict)]
    elif isinstance(info_data, list):
        info_rows = [r for r in info_data if isinstance(r, dict)]
    if not info_rows:
        return make_failure(
            operation="get_tickers",
            exchange=name,
            account=account or "",
            code="MARKETS_READ_FAILED",
            message="Raydium public info missing rows.",
        )

    # Optional dynamic futures snapshot. We treat this as best-effort;
    # missing or failed call yields rows with None dynamic fields
    # rather than a hard failure.
    fut_by_symbol: Dict[str, Dict[str, Any]] = {}
    try:
        fut_payload = _public_get("/v1/public/futures")
        fut_data = fut_payload.get("data") if isinstance(fut_payload, dict) else None
        fut_rows: List[Dict[str, Any]] = []
        if isinstance(fut_data, dict):
            raw_rows = fut_data.get("rows") or []
            if isinstance(raw_rows, list):
                fut_rows = [r for r in raw_rows if isinstance(r, dict)]
        elif isinstance(fut_data, list):
            fut_rows = [r for r in fut_data if isinstance(r, dict)]
        for row in fut_rows:
            sym = str(row.get("symbol") or "").strip()
            if sym:
                fut_by_symbol[sym] = row
    except Exception:  # noqa: BLE001
        pass

    filters = _raydium_filter_symbols(request.get("symbols"))
    tickers: Dict[str, CanonicalMarketPrice] = {}
    for row in info_rows:
        native = str(row.get("symbol") or "").strip()
        if not native:
            continue
        if filters and native not in filters:
            continue
        display = str(
            row.get("display_symbol_name")
            or _symbol_from_orderly(native)
            or native
        ).strip() or native
        # Quote ticker: prefer the info row's quote_ticker/quote_token,
        # default to USDC since these are all USDC-settled perps on
        # Orderly.
        quote = str(
            row.get("quote_ticker")
            or row.get("quote_token")
            or "USDC"
        ).strip().upper() or "USDC"
        base = str(
            row.get("base_ticker")
            or row.get("base_token")
            or display
        ).strip().upper() or display
        quote_tick = _raydium_decimal_text(row.get("quote_tick"))
        base_tick = _raydium_decimal_text(row.get("base_tick"))
        min_size = _raydium_decimal_text(_raydium_first_present(
            row.get("base_min"), row.get("min_quantity"),
        ))
        min_notional = _raydium_decimal_text(row.get("min_notional"))

        fut = fut_by_symbol.get(native) or {}
        mark = _raydium_decimal_text(_raydium_first_present(
            fut.get("mark_price"), fut.get("markPrice"),
        ))
        oracle = _raydium_decimal_text(_raydium_first_present(
            fut.get("index_price"), fut.get("indexPrice"),
        ))
        funding = _raydium_decimal_text(_raydium_first_present(
            fut.get("last_funding_rate"), fut.get("est_funding_rate"),
        ))
        open_interest = _raydium_decimal_text(fut.get("open_interest"))
        # Quote-volume alias (24h_amount is USDC turnover).
        turnover = _raydium_decimal_text(fut.get("24h_amount"))
        quote_volume = turnover
        base_volume = _raydium_decimal_text(fut.get("24h_volume"))
        # change_24h_pct derived from venue-provided 24h anchors.
        change_decimal: Optional["Decimal"] = None
        try:
            from decimal import Decimal as _Decimal
            open_d = fut.get("24h_open")
            close_d = fut.get("24h_close")
            if open_d is not None and close_d is not None:
                op = _Decimal(str(open_d))
                cl = _Decimal(str(close_d))
                if op > 0:
                    change_decimal = (cl - op) / op * _Decimal("100")
        except Exception:  # noqa: BLE001
            change_decimal = None
        change_text: Optional[str] = None
        if change_decimal is not None and change_decimal.is_finite():
            rendered = format(change_decimal.normalize(), "f")
            if "." in rendered:
                rendered = rendered.rstrip("0").rstrip(".") or "0"
            change_text = rendered

        tickers[native] = CanonicalMarketPrice(
            requested_symbol=native,
            market=native,
            symbol=native,
            native_symbol=native,
            display_symbol=display,
            display_name=display,
            base=base,
            quote=quote,
            market_type="perp",
            mark_price=mark,
            price=mark,
            oracle_price=oracle,
            funding_rate=funding,
            open_interest=open_interest,
            turnover_24h=turnover,
            volume_24h_quote=quote_volume,
            volume_24h_base=base_volume,
            change_24h_pct=change_text,
            price_increment=quote_tick,
            size_increment=base_tick,
            minimum_size=min_size,
            minimum_notional=min_notional,
        )
    return make_success(
        operation="get_tickers",
        exchange=name,
        account=account or "",
        tickers_batch=CanonicalTickersBatch(
            tickers=tickers,
            source="raydium_orderly_public",
            refresh_status="ok",
        ),
    )
