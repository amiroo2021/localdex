"""Shared instrument candidate picker used by Telegram /trade and WebTrade.

Mirrors TradeWizard._build_priced_candidates / catalog ranking / market_price
enrichment so both surfaces show the same native symbols and prices for a
given (exchange, account, query). Does not invent venue instrument ids.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

INSTRUMENT_LOOKUP_INFRASTRUCTURE_ERRORS = frozenset(
    {
        "AGENT_EXCEPTION",
        "ACCOUNT_MISMATCH",
        "INVALID_AGENT_RESPONSE",
        "INSTRUMENT_RESOLUTION_UNAVAILABLE",
        "MARKET_CATALOG_UNAVAILABLE",
        "UNKNOWN_EXCHANGE",
        "ACCOUNT_NOT_CONFIGURED",
    }
)


def is_instrument_lookup_unavailable(code: Any, data: Any = None) -> bool:
    """True when lookup did not complete and must not be reported as not-found."""
    if isinstance(data, dict):
        if data.get("lookup_performed") is False:
            return True
        if str(data.get("status") or "").strip().lower() == "unavailable":
            return True
    normalized = str(code or "").strip().upper()
    return normalized in INSTRUMENT_LOOKUP_INFRASTRUCTURE_ERRORS

# Single shared safety cap for Telegram /trade and WebTrade candidate chips.
# Must stay identical so both surfaces show the same native list (e.g. silver → 5).
INSTRUMENT_PICK_MAX = 5
# Back-compat aliases (same value — never diverge).
INSTRUMENT_PICK_MAX_TELEGRAM = INSTRUMENT_PICK_MAX
INSTRUMENT_PICK_MAX_TRADEMENU = INSTRUMENT_PICK_MAX

_CONCEPT_GROUPS: Tuple[frozenset, ...] = (
    frozenset({"GOLD", "XAU", "XAUUSD", "XAUUSDT", "XAUUST"}),
    frozenset({"SILVER", "XAG", "XAGUSD", "XAGUSDT"}),
    frozenset({"OIL", "WTI", "BRENT", "CRUDE", "CL", "OILUSD", "CRUDEOIL"}),
    frozenset({"NATGAS", "NG", "GAS", "HENRY", "NATGASUSD"}),
    frozenset({"BTC", "BITCOIN", "XBT", "BTCUSD", "BTCUSDT"}),
    frozenset({"ETH", "ETHEREUM", "ETHER", "ETHUSD", "ETHUSDT"}),
    frozenset({"SOL", "SOLANA", "SOLUSD", "SOLUSDT"}),
)
_QUOTE_NOISE = frozenset({"USD", "USDT", "USDC", "PERP", "P", "USDTM", "USDCM"})


def candidate_symbol(item: Any) -> str:
    if isinstance(item, dict):
        return str(
            item.get("symbol")
            or item.get("native_symbol")
            or item.get("instrument")
            or item.get("market")
            or item.get("route_symbol")
            or ""
        ).strip()
    return str(item or "").strip()


def _tokenize_instrument(text: str) -> List[str]:
    raw = str(text or "").strip().upper()
    if not raw:
        return []
    parts = [p for p in re.split(r"[^A-Z0-9]+", raw) if p]
    out: List[str] = []
    for p in parts:
        if p in _QUOTE_NOISE:
            continue
        out.append(p)
        for suffix in ("USDT", "USDC", "USD", "PERP"):
            if p.endswith(suffix) and len(p) > len(suffix):
                base = p[: -len(suffix)]
                if base and base not in out:
                    out.append(base)
    return out


def symbol_search_hints(requested: str) -> List[str]:
    raw = str(requested or "").strip().upper()
    if not raw:
        return []
    hints: List[str] = [raw]
    hints.extend(_tokenize_instrument(raw))
    for suffix in ("USDT", "USDC", "USD", "PERP"):
        if raw.endswith(suffix) and len(raw) > len(suffix):
            prefix = raw[: -len(suffix)]
            if prefix and prefix not in hints:
                hints.append(prefix)
    expanded: List[str] = []
    for seed in list(hints):
        for group in _CONCEPT_GROUPS:
            if seed in group:
                for token in group:
                    if token not in hints and token not in expanded:
                        expanded.append(token)
    hints.extend(expanded)
    seen: set[str] = set()
    out: List[str] = []
    for h in hints:
        if h and h not in seen:
            seen.add(h)
            out.append(h)
    return out


def list_instruments(
    desk: Any,
    exchange: str,
    account: str,
    *,
    query: Optional[str] = None,
    chain: str = "",
    limit: int = 500,
) -> List[Dict[str, Any]]:
    """Fetch venue instruments for ``account`` (never cross-account).

    When ``query`` is set it is forwarded so brokers with large catalogs
    (e.g. PUPrime 1400+ symbols) still return SOLUSD for \"SOL\" instead of
    only the first N alphabetical rows.
    """
    req: Dict[str, Any] = {
        "operation": "list_instruments",
        "exchange": exchange,
        "account": account,
        "limit": int(limit) if limit else 500,
    }
    if str(exchange).lower() in {"pacifica", "ondoperps", "nado", "bullet", "qfex"}:
        req["include_liquidity"] = True

    if chain:
        req["chain"] = chain

    q = str(query or "").strip()
    if q:
        req["query"] = q
        # Query path: enough room for prefix/substring variants.
        req["limit"] = max(int(limit or 0), 300)
    try:
        response = desk.execute(req)
    except Exception as exc:  # noqa: BLE001
        logger.warning("list_instruments failed: %s", exc)
        return []
    if not getattr(response, "success", False):
        return []
    data = getattr(response, "data", None)
    if not isinstance(data, dict):
        return []
    records = data.get("instruments")
    if not isinstance(records, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        # Normalize symbol field for rankers (agents may only set native_symbol).
        sym = str(
            item.get("symbol")
            or item.get("native_symbol")
            or item.get("instrument")
            or item.get("market")
            or item.get("route_symbol")
            or item.get("display_symbol")
            or item.get("name")
            or ""
        ).strip()
        if not sym:
            continue
        row = dict(item)
        row["symbol"] = sym
        row.setdefault("native_symbol", sym)
        out.append(row)
    return out


def market_price_text(desk: Any, exchange: str, account: str, symbol: str, *, chain: str = "") -> Optional[str]:
    try:
        response = desk.execute(
            {
                "operation": "market_price",
                "exchange": exchange,
                "account": account,
                "symbol": symbol,
                **({"chain": chain} if chain else {}),
            }
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("market_price(%s) failed: %s", symbol, exc)
        return None
    if not getattr(response, "success", False):
        return None
    candidates: List[Any] = []
    mp_obj = getattr(response, "market_price", None)
    if mp_obj is not None:
        if isinstance(mp_obj, dict):
            candidates.extend(
                [mp_obj.get("mark_price"), mp_obj.get("price"), mp_obj.get("last_external_price")]
            )
        else:
            candidates.extend(
                [
                    getattr(mp_obj, "mark_price", None),
                    getattr(mp_obj, "price", None),
                    getattr(mp_obj, "last_external_price", None),
                ]
            )
    data = getattr(response, "data", None)
    if isinstance(data, dict):
        candidates.extend([data.get("mark_price"), data.get("price"), data.get("mark")])
    for raw in candidates:
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        try:
            dec = Decimal(text)
        except Exception:  # noqa: BLE001
            continue
        # Reject zero/negative — agents that coerce missing quotes to "0"
        # must not paint the picker as "ETHUSD · 0".
        if dec.is_finite() and dec > 0:
            return format(dec.normalize(), "f")
    return None



_PERP_TYPES = {"perp", "perpetual", "futures", "future", "swap"}
_SPOT_TYPES = {"spot", "cash"}


def _liquidity_decimal(value):
    if value is None or isinstance(value, bool):
        return None

    try:
        number = Decimal(str(value).strip())
    except Exception:
        return None

    if not number.is_finite() or number < 0:
        return None

    return number


def _picker_eligible(row, exchange, market_type):
    kind = str(row.get("market_type") or "").lower()

    if market_type == "spot" and kind in _PERP_TYPES:
        return False

    if market_type == "perp" and kind in _SPOT_TYPES:
        return False

    if market_type == "spot" or kind in _SPOT_TYPES:
        return True

    oi = _liquidity_decimal(row.get("open_interest_usd"))
    native_oi = _liquidity_decimal(row.get("open_interest"))

    if oi == 0 or native_oi == 0:
        return False

    if str(exchange).lower() == "hyperliquid":
        return oi is not None and oi > 0

    return True


def _liquidity_rank(row, market_type):
    oi = _liquidity_decimal(row.get("open_interest_usd"))
    volume = _liquidity_decimal(row.get("volume_24h_usd"))
    missing = Decimal("-1")

    if market_type != "spot" and oi is not None and oi > 0:
        return (
            2,
            oi,
            volume if volume is not None else missing,
        )

    if volume is not None:
        return (1, Decimal(0), volume)

    return (0, Decimal(0), missing)


def _strong_instrument_match(row, requested):
    hints = set(symbol_search_hints(requested))

    symbol = candidate_symbol(row).split(":")[-1]
    tokens = set(_tokenize_instrument(symbol))

    for key in ("display_name", "display_symbol", "base"):
        tokens.update(
            _tokenize_instrument(str(row.get(key) or ""))
        )

    return bool(hints & tokens)


def _compact_usd(number):
    for scale, suffix in (
        (Decimal("1000000000"), "B"),
        (Decimal("1000000"), "M"),
        (Decimal("1000"), "K"),
    ):
        if number >= scale:
            return f"${number / scale:,.2f}{suffix}"

    return f"${number:,.2f}"


def candidate_liquidity_label(row):
    if not isinstance(row, dict):
        return ""

    oi = _liquidity_decimal(row.get("open_interest_usd"))
    volume = _liquidity_decimal(row.get("volume_24h_usd"))
    kind = str(row.get("market_type") or "").lower()

    if kind not in _SPOT_TYPES and oi is not None:
        return "OI " + _compact_usd(oi)

    if volume is not None:
        return "24h Vol " + _compact_usd(volume)

    return ""


def rank_catalog_candidates(
    catalog: List[Dict[str, Any]],
    requested: str,
    *,
    liquidity_aware: bool = False,
) -> List[Dict[str, Any]]:
    if not catalog:
        return []
    req = str(requested or "").strip().upper()
    hints = symbol_search_hints(req)
    hint_set = {h.upper() for h in hints}

    def _local_rank() -> List[Dict[str, Any]]:
        scored: List[Tuple[int, float, str, Dict[str, Any]]] = []
        for raw in catalog:
            if not isinstance(raw, dict):
                continue
            sym = candidate_symbol(raw)
            if not sym:
                continue
            up = sym.upper()
            compact = up.replace(".", "").replace("-", "").replace("_", "").replace(" ", "")
            base = str(raw.get("base") or "").strip().upper()
            display = str(raw.get("display_name") or raw.get("displayName") or "").strip().upper()
            desc = str(
                raw.get("description") or raw.get("long_name") or raw.get("longName") or ""
            ).strip().upper()
            path = str(raw.get("path") or "").strip().upper()
            tokens = set(_tokenize_instrument(up))
            if base:
                tokens.update(_tokenize_instrument(base))
            if display:
                tokens.update(_tokenize_instrument(display))
            if desc:
                tokens.update(_tokenize_instrument(desc))

            score = 0
            # Priority: exact > prefix > token/concept > substring.
            if up == req or compact == req:
                score += 200
            elif up.startswith(req) or compact.startswith(req):
                score += 150
                # Bare base query (SOL) → prefer USD/USDT quotes over SOLJPY etc.
                rest = up[len(req):] if up.startswith(req) else compact[len(req):]
                if rest in {"USD", "USDT", "USDC", "UST"}:
                    score += 40
                elif rest in {"EUR", "GBP", "JPY", "AUD", "CAD", "CHF"}:
                    score += 5
            elif any(up.startswith(h) or compact.startswith(h) for h in hint_set if len(h) >= 3):
                score += 130
            if base and base == req:
                score += 80
            # Concept / token hits (SOL → SOLUSD via SOLANA group).
            if req in tokens or any(h in tokens for h in hint_set if len(h) >= 3):
                score += 100
            overlap = tokens & hint_set
            if overlap:
                score += 40
            blob = " ".join(x for x in (up, base, display, desc, path) if x)
            for h in sorted(hint_set, key=len, reverse=True):
                if len(h) >= 3 and h in blob:
                    # Prefer real crypto path matches over accidental substrings.
                    if h == req and up.startswith(h):
                        score += 50
                    elif h == req:
                        score += 30
                    else:
                        score += 15
                    break
            # Penalize very short symbols that only fuzzy-match a longer query (SO vs SOL).
            if len(up) < len(req) and not req.startswith(up):
                score -= 40
            if len(up) <= 2 and len(req) >= 3:
                score -= 30
            # Accidental substring: USOUSD contains neither SOL as prefix — mild score only via fuzzy.
            best_ratio = 0.0
            for cand_txt in (up, base, display, *tokens):
                if not cand_txt:
                    continue
                r = SequenceMatcher(None, req, cand_txt).ratio()
                if r > best_ratio:
                    best_ratio = r
                for h in hint_set:
                    if h == req:
                        continue
                    r2 = SequenceMatcher(None, h, cand_txt).ratio()
                    if r2 > best_ratio:
                        best_ratio = r2
            if best_ratio >= 0.9:
                score += 40
            elif best_ratio >= 0.75:
                score += 25
            elif best_ratio >= 0.55:
                score += 10
            elif best_ratio >= 0.4:
                score += 3

            if score <= 0:
                continue
            entry = {
                **raw,
                "symbol": sym,
                "display_name": str(raw.get("display_name") or raw.get("displayName") or "").strip(),
                "score": score,
                "fuzzy": round(best_ratio, 3),
            }
            if raw.get("price") is not None:
                entry["price"] = str(raw.get("price"))
            scored.append((score, best_ratio, up, entry))

        scored.sort(key=lambda t: (-t[0], -t[1], t[2]))
        if not scored:
            return []
        if liquidity_aware:
            strong = [
                t for t in scored
                if _strong_instrument_match(t[3], requested)
            ]
            if strong:
                return [t[3] for t in strong]

        best = scored[0][0]
        # Keep strong matches; always retain exact/prefix tier if present.
        floor = max(80, int(best * 0.5)) if best >= 100 else (40 if best >= 40 else max(15, int(best * 0.5)))
        keep = [t for t in scored if t[0] >= floor]
        if not keep:
            keep = scored[: min(3, len(scored))]
        return [t[3] for t in keep]

    # Prefer local exact/prefix ranking for short ticker queries.
    local = _local_rank()
    if local:
        top = int(local[0].get("score") or 0)
        if top >= 100 or any(
            str(e.get("symbol") or "").upper().startswith(req) for e in local if req
        ):
            return local

    return local


def enrich_candidate_prices(
    desk: Any,
    exchange: str,
    account: str,
    candidates: List[Dict[str, Any]],
    *,
    limit: int = INSTRUMENT_PICK_MAX_TELEGRAM,
    capabilities: Optional[Sequence[str]] = None,
    chain: str = "",
    fetch_missing_prices: bool = True,
) -> List[Dict[str, Any]]:
    caps = set(capabilities or [])
    supports_price = fetch_missing_prices and (
        (not caps) or ("market_price" in caps)
    )
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for item in candidates:
        sym = candidate_symbol(item)
        if not sym:
            continue
        key = sym.upper()
        if key in seen:
            continue
        seen.add(key)
        entry = dict(item) if isinstance(item, dict) else {"symbol": sym}
        entry["symbol"] = sym
        # Normalize native field for WebTrade / Telegram consumers.
        entry["native_symbol"] = sym
        if entry.get("display_name") in (None, ""):
            entry["display_name"] = sym
        if not entry.get("price") and supports_price:
            price = market_price_text(desk, exchange, account, sym, chain=chain)
            if price:
                entry["price"] = price
                entry["last_price"] = price
        elif entry.get("price") is not None:
            entry["last_price"] = entry.get("price")
        out.append(entry)
        if len(out) >= limit:
            break
    return out




# Only qualified exchanges receive additional bulk ticker reads.
# Hyperliquid already supplies normalized liquidity in its catalog.

_BULK_LIQUIDITY_EXCHANGES = frozenset({
    "apex",
    "edgex",
    "lighter",
    "raydium",
    "rise",
})

# Verified upstream base-asset OI units.
_BASE_QUANTITY_OI_EXCHANGES = frozenset({
    "raydium",
})

_USD_QUOTE_CURRENCIES = frozenset({
    "USD", "USDC", "USDT",
})


def _bulk_liquidity_enabled(exchange, capabilities, market_type):
    return (
        str(exchange).lower() in _BULK_LIQUIDITY_EXCHANGES
        and "get_tickers" in capabilities
        and market_type == "perp"
    )


def _enrich_bulk_liquidity(
    desk, exchange, account, rows, *, chain=""
):
    pending = [
        row for row in rows
        if row.get("open_interest_usd") is None
        or row.get("volume_24h_usd") is None
    ]

    if not pending:
        return

    symbols = list(dict.fromkeys(
        candidate_symbol(row)
        for row in pending
        if candidate_symbol(row)
    ))

    if not symbols:
        return

    request = {
        "operation": "get_tickers",
        "exchange": exchange,
        "account": account,
        "symbols": symbols,
    }

    if chain:
        request["chain"] = chain

    try:
        response = desk.execute(request)

        if (
            not getattr(response, "success", False)
            or getattr(response, "operation", None) != "get_tickers"
            or getattr(response, "exchange", None) != exchange
            or getattr(response, "account", None) != account
        ):
            return

        batch = getattr(response, "tickers_batch", None)

        if hasattr(batch, "to_dict"):
            batch = batch.to_dict()

        if not isinstance(batch, dict):
            return

        tickers = batch.get("tickers")

        if not isinstance(tickers, dict):
            return

        stale = {
            str(symbol).upper()
            for symbol in (batch.get("stale_symbols") or [])
        }

        indexed = {
            str(key).upper(): value
            for key, value in tickers.items()
        }

        for row in pending:
            native = candidate_symbol(row)
            key = native.upper()

            if key in stale:
                continue

            ticker = indexed.get(key)

            if hasattr(ticker, "to_dict"):
                ticker = ticker.to_dict()

            if not isinstance(ticker, dict):
                continue

            ticker_native = str(
                ticker.get("native_symbol")
                or ticker.get("symbol")
                or ""
            ).upper()

            # Never transfer liquidity between different markets.
            if ticker_native != key:
                continue

            ticker_type = str(
                ticker.get("market_type") or ""
            ).lower()

            if ticker_type in _SPOT_TYPES:
                continue

            price = _liquidity_decimal(
                ticker.get("mark_price")
            )

            if price is not None and price > 0:
                if not row.get("price"):
                    row["price"] = str(price)

            quote = str(
                ticker.get("quote")
                or row.get("quote")
                or ""
            ).upper()

            oi = _liquidity_decimal(
                ticker.get("open_interest")
            )

            if oi is not None:
                row["open_interest"] = str(oi)

            oi_usd = _liquidity_decimal(
                ticker.get("open_interest_usd")
            )

            if oi_usd is None and oi == 0:
                oi_usd = Decimal(0)

            if (
                oi_usd is None
                and oi is not None
                and price is not None
                and price > 0
                and quote in _USD_QUOTE_CURRENCIES
                and str(exchange).lower()
                    in _BASE_QUANTITY_OI_EXCHANGES
            ):
                oi_usd = oi * price

            if oi_usd is not None:
                row["open_interest_usd"] = str(oi_usd)

            volume = _liquidity_decimal(
                ticker.get("volume_24h_usd")
            )

            if (
                volume is None
                and quote in _USD_QUOTE_CURRENCIES
            ):
                volume = _liquidity_decimal(
                    ticker.get("volume_24h_quote")
                )

                if volume is None:
                    volume = _liquidity_decimal(
                        ticker.get("turnover_24h")
                    )

            if volume is not None:
                row["volume_24h_usd"] = str(volume)

    except Exception as exc:
        # Market-data failures must not break instrument discovery.
        logger.warning(
            "Bulk liquidity lookup failed: %s (%s)",
            exchange,
            type(exc).__name__,
        )



_PRICE_LIQUIDITY_EXCHANGES = frozenset({
    "azverse",
    "bulk",
    "arch",
    "aster",
    "blinktest",
    "imperial",
    "popdex",
})


def _price_liquidity_enabled(exchange, capabilities, market_type):
    return (
        str(exchange).lower() in _PRICE_LIQUIDITY_EXCHANGES
        and "market_price" in capabilities
        and market_type == "perp"
    )


def _enrich_price_liquidity(
    desk, exchange, account, rows, catalog, *, chain=""
):
    # Existing catalogs may provide a display symbol and a
    # different venue-native symbol. Do not mix their liquidity.

    identities = {}

    for raw in catalog:
        key = candidate_symbol(raw).upper()

        native = str(
            raw.get("native_symbol")
            or candidate_symbol(raw)
        ).strip()

        if key and native:
            identities.setdefault(key, set()).add(native)

    for row in rows:

        if row.get("volume_24h_usd") is not None:
            continue

        symbol = candidate_symbol(row)

        if not symbol:
            continue

        native_ids = identities.get(
            symbol.upper(), {symbol}
        )

        # A display alias that maps to multiple native markets
        # cannot safely receive a single market's liquidity.
        if len(native_ids) != 1:
            continue

        native = next(iter(native_ids))

        request = {
            "operation": "market_price",
            "exchange": exchange,
            "account": account,
            "symbol": native,
            "include_liquidity": True,
        }

        if chain:
            request["chain"] = chain

        try:
            response = desk.execute(request)

            if (
                not getattr(response, "success", False)
                or getattr(response, "operation", None)
                    != "market_price"
                or getattr(response, "exchange", None)
                    != exchange
                or getattr(response, "account", None)
                    != account
            ):
                continue

            snapshot = getattr(
                response, "market_price", None
            )

            if hasattr(snapshot, "to_dict"):
                snapshot = snapshot.to_dict()

            if not isinstance(snapshot, dict):
                continue

            returned_native = str(
                snapshot.get("native_symbol")
                or snapshot.get("market")
                or snapshot.get("symbol")
                or ""
            ).upper()

            if returned_native != native.upper():
                continue

            kind = str(
                snapshot.get("market_type") or ""
            ).lower()

            if kind in _SPOT_TYPES:
                continue

            price = _liquidity_decimal(
                snapshot.get("mark_price")
            )

            if price is None or price <= 0:
                price = _liquidity_decimal(
                    snapshot.get("price")
                )

            if price is not None and price > 0:
                row["price"] = str(price)

            quote = str(
                snapshot.get("quote")
                or row.get("quote")
                or ""
            ).upper()

            usd_quote = (
                quote in _USD_QUOTE_CURRENCIES
                or (
                    str(exchange).lower() == "arch"
                    and quote == "AUSD"
                )
            )

            volume = _liquidity_decimal(
                snapshot.get("volume_24h_usd")
            )

            if volume is None and usd_quote:
                volume = _liquidity_decimal(
                    snapshot.get("volume_24h_quote")
                )

                if volume is None:
                    volume = _liquidity_decimal(
                        snapshot.get("turnover_24h")
                    )

            if volume is not None:
                row["volume_24h_usd"] = str(volume)

            oi = _liquidity_decimal(
                snapshot.get("open_interest")
            )

            if oi is not None:
                row["open_interest"] = str(oi)

            oi_usd = _liquidity_decimal(
                snapshot.get("open_interest_usd")
            )

            if oi_usd is not None:
                row["open_interest_usd"] = str(oi_usd)

        except Exception as exc:
            logger.warning(
                "Market liquidity lookup failed: %s (%s)",
                exchange,
                type(exc).__name__,
            )


def build_priced_candidates(
    desk: Any,
    exchange: str,
    account: str,
    requested: str,
    *,
    primary_native: Optional[str] = None,
    agent_candidates: Optional[List[Any]] = None,
    limit: int = INSTRUMENT_PICK_MAX_TELEGRAM,
    capabilities: Optional[Sequence[str]] = None,
    chain: str = "",
    market_type: str = "perp",
    fetch_missing_prices: bool = True,
) -> List[Dict[str, Any]]:

    if limit <= 0:
        return []

    caps = set(capabilities or [])

    if not caps:
        try:
            caps = set(desk.capabilities(exchange) or [])
        except Exception:
            caps = set()

    merged = {}
    requested_key = str(requested or "").strip().upper()

    def push(item, score=0, authoritative=False, primary=False):
        sym = candidate_symbol(item)

        if not sym:
            return

        key = sym.upper()

        if key not in merged:
            merged[key] = {
                "symbol": sym,
                "native_symbol": sym,
                "score": score,
            }

        row = merged[key]

        if primary:
            row["primary"] = True

        if isinstance(item, dict):
            for field, value in item.items():
                if field in (
                    "symbol", "native_symbol", "score", "primary"
                ):
                    continue

                if value is None or value == "":
                    continue

                if authoritative or row.get(field) in (None, ""):
                    row[field] = value

    if primary_native:
        push(primary_native, score=1000, primary=True)

    for item in agent_candidates or []:
        push(item, score=900)

    catalog = []

    if "list_instruments" in caps:
        catalog = list_instruments(
            desk, exchange, account,
            query=requested,
            chain=chain,
        )

    # Merge catalog liquidity into agent-provided candidates
    # before excluding zero-OI instruments.

    for raw in catalog:
        if candidate_symbol(raw).upper() in merged:
            push(raw, authoritative=True)

    eligible_catalog = [
        row for row in catalog
        if _picker_eligible(row, exchange, market_type)
    ]

    bulk_enabled = _bulk_liquidity_enabled(
        exchange, caps, market_type
    )

    price_enabled = _price_liquidity_enabled(
        exchange, caps, market_type
    )

    liquidity_aware = bulk_enabled or price_enabled or any(
        _liquidity_rank(row, market_type)[0] > 0
        for row in eligible_catalog
    )

    for ranked in rank_catalog_candidates(
        eligible_catalog,
        requested,
        liquidity_aware=liquidity_aware,
    ):
        push(
            ranked,
            score=ranked.get("score", 0),
            authoritative=True,
        )

    rows = list(merged.values())

    # Preserve exact native identity.

    qualified = (
        ":" in requested_key
        and str(exchange).lower() == "hyperliquid"
        and market_type != "spot"
    )

    exact_primary = (
        primary_native
        and str(primary_native).upper() == requested_key
    )

    if qualified or exact_primary:
        rows = [
            row for row in rows
            if candidate_symbol(row).upper() == requested_key
        ]

    if bulk_enabled:
        _enrich_bulk_liquidity(
            desk,
            exchange,
            account,
            rows,
            chain=chain,
        )

    elif price_enabled:
        _enrich_price_liquidity(
            desk,
            exchange,
            account,
            rows,
            catalog,
            chain=chain,
        )

    rows = [
        row for row in rows
        if _picker_eligible(row, exchange, market_type)
    ]

    if liquidity_aware:
        strong = [
            row for row in rows
            if _strong_instrument_match(row, requested)
        ]

        if strong:
            rows = strong

    for row in rows:
        row.setdefault("market_type", market_type)

    rows.sort(
        key=lambda row: _liquidity_rank(row, market_type),
        reverse=True,
    )

    return enrich_candidate_prices(
        desk, exchange, account, rows,
        limit=limit,
        capabilities=list(caps),
        chain=chain,
        fetch_missing_prices=fetch_missing_prices,
    )


def resolve_with_candidates(
    desk: Any,
    exchange: str,
    account: str,
    symbol: str,
    *,
    limit: int = INSTRUMENT_PICK_MAX,
) -> Dict[str, Any]:
    """One-shot resolve for WebTrade: unique | ambiguous (priced) | not found.

    Returns a plain dict consumable by WebTradeService /api/instruments/resolve.
    """
    requested = str(symbol or "").strip()
    try:
        caps = list(desk.capabilities(exchange) or [])
    except Exception:  # noqa: BLE001
        caps = []

    primary_native: Optional[str] = None
    agent_error_candidates: List[Any] = []
    resolve_error_code: Optional[str] = None
    resolve_error_message: Optional[str] = None
    instrument_payload: Optional[Dict[str, Any]] = None
    format_meta: Dict[str, Any] = {}

    if "resolve_instrument" in caps:
        try:
            response = desk.execute(
                {
                    "operation": "resolve_instrument",
                    "exchange": exchange,
                    "account": account,
                    "symbol": requested,
                }
            )
        except Exception as exc:  # noqa: BLE001
            resolve_error_code = "AGENT_EXCEPTION"
            resolve_error_message = str(exc)
            response = None
        if response is not None:
            if getattr(response, "success", False):
                inst = getattr(response, "instrument", None)
                if inst is not None:
                    if hasattr(inst, "to_dict"):
                        instrument_payload = inst.to_dict()
                    elif isinstance(inst, dict):
                        instrument_payload = dict(inst)
                    else:
                        instrument_payload = {
                            "symbol": str(getattr(inst, "symbol", "") or "").strip(),
                            "display_name": str(getattr(inst, "display_name", "") or "").strip(),
                            "requested_symbol": str(getattr(inst, "requested_symbol", "") or "").strip(),
                            "price_increment": getattr(inst, "price_increment", None),
                            "size_increment": getattr(inst, "size_increment", None),
                        }
                    primary_native = str((instrument_payload or {}).get("symbol") or "").strip() or None
                    if instrument_payload:
                        format_meta = {
                            k: instrument_payload.get(k)
                            for k in (
                                "price_increment",
                                "size_increment",
                                "price_decimals",
                                "size_decimals",
                            )
                            if instrument_payload.get(k) is not None
                        }
                if not primary_native:
                    resolve_error_code = "INSTRUMENT_NOT_FOUND"
                    resolve_error_message = "Instrument not found."
            else:
                err = getattr(response, "error", None)
                resolve_error_code = str(getattr(err, "code", "") or "INSTRUMENT_NOT_FOUND")
                resolve_error_message = str(
                    getattr(err, "message", "") or "Instrument not found."
                )
                data = getattr(response, "data", None)
                if isinstance(data, dict):
                    raw_cands = data.get("candidates")
                    if isinstance(raw_cands, list):
                        agent_error_candidates = list(raw_cands)

    # Unique success with no need to pick — same as Telegram continuing after Agree.
    if primary_native and resolve_error_code is None:
        # Still build candidates for optional confirm UI; WebTrade may open chart directly.
        candidates = build_priced_candidates(
            desk,
            exchange,
            account,
            requested,
            primary_native=primary_native,
            agent_candidates=agent_error_candidates,
            limit=limit,
            capabilities=caps,
        )
        if (
            len(candidates) != 1
            or candidate_symbol(candidates[0]) != primary_native
        ):
            return {
                "success": False,
                "status": "ambiguous" if candidates else "not_found",
                "query": requested,
                "requested_symbol": requested,
                "native_symbol": None,
                "error": {
                    "code": "INSTRUMENT_SELECTION_REQUIRED",
                    "message": "Select an eligible instrument.",
                },
                "candidates": candidates,
            }

        return {
            "success": True,
            "status": "resolved",
            "query": requested,
            "requested_symbol": requested,
            "native_symbol": primary_native,
            "instrument": instrument_payload or {"symbol": primary_native},
            "display": f"{requested} → {primary_native}",
            "format_meta": format_meta,
            "candidates": candidates,
        }

    candidates = build_priced_candidates(
        desk,
        exchange,
        account,
        requested,
        primary_native=None,
        agent_candidates=agent_error_candidates,
        limit=limit,
        capabilities=caps,
    )

    if candidates:
        # Ambiguous or catalog-only hits — user must pick (never auto-guess).
        return {
            "success": False,
            "status": "ambiguous",
            "query": requested,
            "requested_symbol": requested,
            "native_symbol": None,
            "display": f"{requested} → multiple matches",
            "error": {
                "code": resolve_error_code or "INSTRUMENT_AMBIGUOUS",
                "message": resolve_error_message
                or f'Multiple instruments match "{requested}".',
            },
            "candidates": candidates,
        }

    return {
        "success": False,
        "status": "not_found",
        "query": requested,
        "requested_symbol": requested,
        "native_symbol": None,
        "display": f"{requested} → unresolved",
        "error": {
            "code": resolve_error_code or "INSTRUMENT_NOT_FOUND",
            "message": resolve_error_message or "Instrument not found.",
        },
        "candidates": [],
    }
