"""LocalDex on-demand TCP listener for MT5SocketClient v3."""

from __future__ import annotations

from paths import env_file

import asyncio
import logging
import json
import socket
import uuid
from enum import Enum
from types import SimpleNamespace
import re
import threading
import time
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..canonical import (
    CanonicalBalance,
    CanonicalInstrument,
    CanonicalMarketPrice,
    CanonicalOrderGroup,
    CanonicalOrderResult,
    CanonicalCancelGroupResult,
    CanonicalLadderResult,
    CanonicalPortfolioSummary,
    CanonicalPosition,
    CanonicalPositionActionResult,
    CanonicalResponse,
    make_failure,
    make_success,
    sanitize_error_message,
)

name = "mt5"

logger = logging.getLogger(__name__)

_ALIAS_RE = re.compile(r"^[A-Z0-9]+$")
_ACCOUNT_KEY_RE = re.compile(r"^MT5_([A-Za-z0-9]+)_ACCOUNT$", re.IGNORECASE)
_LISTENER_LOCK = threading.Lock()
_BIND_HOST = "0.0.0.0"
_DEFAULT_PORT = 5555
_CONNECT_TIMEOUT = 30.0
_HELLO_TIMEOUT = 2.0

_TF_MAP = {
    "m1": "M1",
    "1m": "M1",
    "m5": "M5",
    "5m": "M5",
    "m15": "M15",
    "15m": "M15",
    "m30": "M30",
    "30m": "M30",
    "h1": "H1",
    "1h": "H1",
    "h4": "H4",
    "4h": "H4",
    "d1": "D1",
    "1d": "D1",
    "w1": "W1",
    "1w": "W1",
    "mn1": "MN1",
}

_WRITE_OPS = frozenset({
    "new_order",
    "close_position",
    "set_tp",
    "set_sl",
    "cancel_order",
    "cancel_orders",
    "cancel_order_group",
    "modify_order",
})




def _load_dotenv_values(path: Path) -> Dict[str, str]:
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        try:
            text = path.read_text(encoding="latin-1")
        except OSError:
            return {}
    values: Dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = value[1:-1]
        values[key] = value
    return values


def _combined_mt5_env() -> Dict[str, str]:
    """Read configuration from the installation-local .env file only."""
    values: Dict[str, str] = {}
    lower_index: Dict[str, str] = {}
    for key, value in _load_dotenv_values(env_file()).items():
        if not key.upper().startswith("MT5_"):
            continue
        if key.upper() in lower_index:
            continue
        values[key] = (value or "").strip()
        lower_index[key.upper()] = key
    return values


def _env_get(env: Dict[str, str], want: str) -> str:
    want_u = want.upper()
    for key, value in env.items():
        if key.upper() == want_u:
            return (value or "").strip()
    return ""


def _discover_accounts() -> List[str]:
    env = _combined_mt5_env()
    aliases: List[str] = []
    seen = set()
    for key, value in env.items():
        match = _ACCOUNT_KEY_RE.match(key)
        if not match or not (value or "").strip():
            continue
        alias = match.group(1).upper()
        if not _ALIAS_RE.match(alias) or alias in seen:
            continue
        seen.add(alias)
        aliases.append(alias.lower())
    return sorted(aliases)


def list_accounts() -> List[str]:
    return _discover_accounts()


def _lookup_account(alias: str) -> Optional[Dict[str, Any]]:
    alias_u = str(alias or "").strip().upper()
    if not alias_u or not _ALIAS_RE.match(alias_u):
        return None
    env = _combined_mt5_env()
    account_no = _env_get(env, f"MT5_{alias_u}_ACCOUNT")
    if not account_no:
        return None
    if not account_no.isdigit() or int(account_no) <= 0:
        raise _OrderError("Invalid MT5 account number", "INVALID_CONFIG")
    symbols: Dict[str, str] = {}
    prefix = f"MT5_{alias_u}_SYMBOL_"
    for key, value in env.items():
        if key.upper().startswith(prefix) and (value or "").strip():
            user_sym = key[len(prefix) :].strip().upper()
            if user_sym:
                symbols[user_sym] = value.strip()
    return {
        "alias": alias_u.lower(),
        "account_no": str(int(account_no)),
        "symbols": symbols,
    }


def capabilities() -> List[str]:
    return [
        "balance",
        "positions_orders",
        "positions_management",
        "new_order",
        "close_position",
        "set_tp",
        "set_sl",
        "cancel_order",
        "cancel_orders",
        "candles",
        "list_instruments",
        "resolve_instrument",
        "market_price",
        "ladder",
    ]


def _dec(value: Any, places: int = 2) -> str:
    try:
        quant = Decimal("1").scaleb(-places)
        return str(Decimal(str(value)).quantize(quant, rounding=ROUND_HALF_UP))
    except Exception:
        return "0.00" if places == 2 else "0"


def _compact_decimal(value: Any) -> str:
    try:
        decimal_value = Decimal(str(value))
    except Exception:
        return "0"
    rendered = format(decimal_value.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".") or "0"
    return rendered


def _as_decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal("0")


def _digits(value: str) -> str:
    return re.sub(r"\D+", "", value or "")


def _resolve_symbol(creds: Dict[str, Any], requested: str) -> str:
    raw = str(requested or "").strip()
    if not raw:
        return ""
    mapped = creds.get("symbols") or {}
    return mapped.get(raw.upper()) or mapped.get(raw) or raw


_MT5_SUFFIX = r"(?:[._#-][A-Z0-9_-]+|M|PRO|RAW|ECN|#)"


def _match_broker_symbols(requested, available, mapped=""):
    items = list(dict.fromkeys(str(s).strip() for s in available if str(s).strip()))
    req = str(requested or "").strip()
    if not req:
        return None, []

    def result(hits):
        return (hits[0] if len(hits) == 1 else None), hits

    def exact(key):
        if key in items:
            return [key]
        return [s for s in items if s.upper() == key.upper()]

    if mapped:
        return result(exact(mapped))

    hits = exact(req)
    if hits:
        return result(hits)

    quotes = r"(?:USD|USDT|USDC|EUR|GBP|JPY)"
    key = re.sub(r"[/_-](?=" + quotes + r"$)", "", req.upper())

    if not re.fullmatch(r"[A-Z0-9]+", key):
        return None, []

    pair = len(key) > 3 and re.search(quotes + r"$", key)
    hits = exact(key if pair else key + "USD")

    if hits:
        return result(hits)

    tail = _MT5_SUFFIX if pair else quotes + _MT5_SUFFIX + "?"
    return result([s for s in items if re.fullmatch(key + tail, s.upper())])


async def _native_for_request(bridge, creds, requested):
    mapped = _resolve_symbol(creds, requested)

    if mapped.upper() == requested.upper():
        mapped = ""

    native, hits = _match_broker_symbols(
        requested, await bridge.get_symbols(), mapped
    )

    if not native:
        if hits:
            raise _OrderError(
                f"Multiple matches for {requested}: {hits[:12]}",
                "INSTRUMENT_AMBIGUOUS"
            )
        raise _OrderError(
            f"No broker symbol for {requested}",
            "INSTRUMENT_NOT_FOUND"
        )

    return native


class _OrderError(RuntimeError):
    def __init__(self, message: str, code: str = "INVALID_REQUEST"):
        super().__init__(message)
        self.code = code


def _info_dec(info: Dict[str, Any], key: str) -> Optional[Decimal]:
    raw = info.get(key)
    if raw in (None, ""):
        return None
    try:
        value = Decimal(str(raw))
    except Exception:
        return None
    if not value.is_finite():
        return None
    return value


def _token_qty_to_lots(token_qty: Decimal, info: Dict[str, Any], *, enforce_max: bool = True) -> Decimal:
    contract = _info_dec(info, "contract_size")
    if contract is None or contract <= 0:
        raise _OrderError(
            "Broker contract size is unavailable; cannot convert token volume to lots.",
            "SYMBOL_INFO_UNAVAILABLE",
        )
    lots = token_qty / contract
    step = _info_dec(info, "volume_step")
    vmin = _info_dec(info, "volume_min")
    vmax = _info_dec(info, "volume_max")
    if step is None or step <= 0 or vmin is None or vmin <= 0:
        raise _OrderError(
            "Broker volume min/step is unavailable; cannot size the order.",
            "SYMBOL_INFO_UNAVAILABLE",
        )
    steps = (lots / step).to_integral_value(rounding=ROUND_DOWN)
    snapped = steps * step
    if snapped != lots:
        raise _OrderError(
            f"Volume { _compact_decimal(token_qty) } is not a valid lot step. "
            f"Min { _compact_decimal(vmin * contract) }, step { _compact_decimal(step * contract) } "
            f"(lots min {_compact_decimal(vmin)} step {_compact_decimal(step)}).",
            "INVALID_VOLUME",
        )
    if lots < vmin:
        raise _OrderError(
            f"Volume is below broker minimum {_compact_decimal(vmin * contract)} "
            f"({_compact_decimal(vmin)} lots).",
            "INVALID_VOLUME",
        )
    if enforce_max and vmax is not None and vmax > 0 and lots > vmax:
        raise _OrderError(
            f"Volume exceeds broker maximum {_compact_decimal(vmax * contract)} "
            f"({_compact_decimal(vmax)} lots).",
            "INVALID_VOLUME",
        )
    return lots


def _exposure_is_buy(side_or_type: Any) -> bool:
    text = str(side_or_type or "").strip().lower()
    return "buy" in text or text == "long"


def _exposure_is_sell(side_or_type: Any) -> bool:
    text = str(side_or_type or "").strip().lower()
    return "sell" in text or text == "short"


def _row_symbol(row: Any) -> str:
    if hasattr(row, "symbol"):
        return str(getattr(row, "symbol", "") or "")
    if isinstance(row, dict):
        return str(row.get("symbol") or "")
    return ""


def _row_volume_lots(row: Any) -> Decimal:
    if hasattr(row, "volume"):
        raw = getattr(row, "volume", 0)
    elif isinstance(row, dict):
        raw = row.get("volume") or row.get("size") or 0
    else:
        raw = 0
    try:
        return abs(Decimal(str(raw)))
    except Exception:
        return Decimal("0")


def _row_type(row: Any) -> str:
    if hasattr(row, "order_type"):
        return str(getattr(row, "order_type", "") or getattr(row, "type", "") or "")
    if isinstance(row, dict):
        return str(row.get("order_type") or row.get("type") or row.get("side") or "")
    return ""


def _same_direction_lots(positions: Any, orders: Any, symbol: str, side: str) -> Decimal:
    want_buy = side == "buy"
    total = Decimal("0")
    native = str(symbol or "")
    for row in list(positions or []) + list(orders or []):
        if _row_symbol(row) != native:
            continue
        is_buy = _exposure_is_buy(_row_type(row))
        is_sell = _exposure_is_sell(_row_type(row))
        if want_buy and is_buy:
            total += _row_volume_lots(row)
        elif (not want_buy) and is_sell:
            total += _row_volume_lots(row)
    return total


def _validate_limit_price(
    side: str,
    price: Decimal,
    info: Dict[str, Any],
    bid: Decimal,
    ask: Decimal,
) -> None:
    if not price.is_finite() or price <= 0 or bid <= 0 or ask <= 0 or bid > ask:
        raise _OrderError("Invalid price or missing live quote", "INVALID_PRICE")
    tick = _info_dec(info, "tick_size") or _info_dec(info, "point")
    if tick is not None and tick > 0:
        ratio = price / tick
        if ratio != ratio.to_integral_value(rounding=ROUND_DOWN):
            raise _OrderError(
                f"Price { _compact_decimal(price) } is not a valid tick size "
                f"({_compact_decimal(tick)}). Enter a revised limit price.",
                "INVALID_PRICE",
            )
    stops = _info_dec(info, "stops_level") or Decimal("0")
    point = _info_dec(info, "point") or Decimal("0")
    min_distance = stops * point if stops > 0 and point > 0 else Decimal("0")
    if side == "buy":
        if ask > 0 and price >= ask:
            raise _OrderError(
                f"BUY LIMIT price must be below ask ({_compact_decimal(ask)}). "
                "Enter a revised limit price; it will not be converted to a market order.",
                "INVALID_PRICE",
            )
        if ask > 0 and min_distance > 0 and (ask - price) < min_distance:
            raise _OrderError(
                f"BUY LIMIT price is too close to ask ({_compact_decimal(ask)}); "
                f"minimum distance is {_compact_decimal(min_distance)}. Enter a revised limit price.",
                "INVALID_PRICE",
            )
        return
    if bid > 0 and price <= bid:
        raise _OrderError(
            f"SELL LIMIT price must be above bid ({_compact_decimal(bid)}). "
            "Enter a revised limit price; it will not be converted to a market order.",
            "INVALID_PRICE",
        )
    if bid > 0 and min_distance > 0 and (price - bid) < min_distance:
        raise _OrderError(
            f"SELL LIMIT price is too close to bid ({_compact_decimal(bid)}); "
            f"minimum distance is {_compact_decimal(min_distance)}. Enter a revised limit price.",
            "INVALID_PRICE",
        )


class _IdentityError(RuntimeError):
    def __init__(self, message, code="ACCOUNT_IDENTITY_UNVERIFIED"):
        super().__init__(message)
        self.code = code


class _WireError(_OrderError):
    def __init__(self, message, code, request_id):
        super().__init__(message, code)
        self.request_id = request_id


class OrderType(Enum):
    BUY_LIMIT = "BUY_LIMIT"
    SELL_LIMIT = "SELL_LIMIT"


class _InboundSession:
    """One temporary Linux listener; only a matching v3 client receives requests."""
    def __init__(self, creds):
        self.creds = creds
        self.sock = None
        self.reader = None

    def __enter__(self):
        # The listener is closed immediately after selecting the desired peer.
        # No idle or background listener, and never SO_REUSEPORT.
        deadline = time.monotonic() + _CONNECT_TIMEOUT
        accepted = malformed = other = 0
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                listener.bind((_BIND_HOST, _DEFAULT_PORT))
                listener.listen(32)
            except OSError as exc:
                raise _OrderError(
                    f"Cannot listen on MT5 port {_DEFAULT_PORT}: {exc}",
                    "MT5_LISTENER_UNAVAILABLE",
                ) from exc
            while time.monotonic() < deadline:
                listener.settimeout(max(0.001, deadline - time.monotonic()))
                try:
                    peer, _ = listener.accept()
                except socket.timeout:
                    break
                accepted += 1
                reader = None
                keep = False
                try:
                    reader = peer.makefile("rb")
                    # Bound the entire hello, even when a peer trickles bytes.
                    expires = min(deadline, time.monotonic() + _HELLO_TIMEOUT)
                    line = bytearray()
                    while len(line) <= 8192:
                        remaining = expires - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("hello timeout")
                        peer.settimeout(remaining)
                        part = reader.read1(8193 - len(line))
                        if not part:
                            break
                        line.extend(part)
                        if b"\n" in part:
                            break
                    if not line.endswith(b"\n") or len(line) > 8192:
                        raise ValueError("Missing or oversized hello")
                    hello = json.loads(line)
                    if (not isinstance(hello, dict) or hello.get("event") != "hello"
                            or hello.get("version") != "3.00"):
                        raise ValueError("Unexpected EA version or handshake")
                    if str(hello.get("account")) != self.creds["account_no"]:
                        other += 1
                        continue
                    peer.settimeout(45)
                    peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    self.sock, self.reader = peer, reader
                    keep = True
                    return self
                except (OSError, ValueError, TypeError, RecursionError):
                    malformed += 1
                    continue
                finally:
                    if not keep:
                        try:
                            if reader is not None:
                                reader.close()
                        finally:
                            peer.close()
        raise _OrderError(
            f"No MT5SocketClient v3 connection from account {self.creds['account_no']} "
            f"within {_CONNECT_TIMEOUT:g} seconds. TCP connections={accepted}, "
            f"invalid/missing hello={malformed}, other accounts={other}.",
            "MT5_ACCOUNT_OFFLINE",
        )

    def __exit__(self, *exc):
        try:
            if self.reader is not None:
                self.reader.close()
        finally:
            if self.sock is not None:
                self.sock.close()

    async def command(self, action, params=None, *, write=False, progress=None):
        request_id = uuid.uuid4().hex
        msg = {"id": request_id, "account": self.creds["account_no"],
               "action": action, "params": params or {}}
        body = (json.dumps(msg, separators=(",", ":"), allow_nan=False) + "\n").encode()
        if len(body) > 4_194_304:
            raise _OrderError("MT5 request exceeds protocol resource limit", "INVALID_REQUEST")
        try:
            self.sock.sendall(body)
            while True:
                line = self.reader.readline(4_194_305)
                if not line or len(line) > 4_194_304 or not line.endswith(b"\n"):
                    raise OSError("Truncated or oversized MT5 response")
                frame = json.loads(line)
                if not isinstance(frame, dict) or frame.get("id") != request_id:
                    raise OSError("MT5 response ID mismatch")
                if str(frame.get("account")) != self.creds["account_no"]:
                    if write:
                        raise _WireError("Account changed during write; reconcile before retry",
                                         "MT5_WRITE_UNCERTAIN", request_id)
                    raise _IdentityError("MT5 terminal login does not match configured account",
                                         "ACCOUNT_IDENTITY_MISMATCH")
                if frame.get("event") == "progress":
                    if progress is not None:
                        try:
                            progress(frame)
                        except Exception:
                            logger.debug("MT5 progress callback failed", exc_info=True)
                    continue
                if type(frame.get("success")) is not bool or not isinstance(frame.get("data"), dict):
                    raise OSError("Malformed MT5 acknowledgement")
                if frame["success"] is not True:
                    data = frame["data"]
                    message = str(frame.get("error_message") or "MT5 command failed")
                    if write and (data.get("status") == "uncertain" or
                                  frame.get("error_code") in (10010, 10012, 10011, 10031) or
                                  "account changed" in message.lower() or "duplicate request" in message.lower()):
                        raise _WireError(message, "MT5_WRITE_UNCERTAIN", request_id)
                    raise _WireError(message, "MT5_BROKER_REJECTED", request_id)
                data = frame.get("data")
                if not isinstance(data, dict):
                    raise OSError("Missing MT5 response data")
                if write:
                    data["_request_id"] = request_id
                return data
        except (_WireError, _IdentityError):
            raise
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            code = "MT5_WRITE_UNCERTAIN" if write else "MT5_READ_FAILED"
            message = f"{action}: {exc}"
            if write:
                message += "; reconcile request " + request_id + " before retry"
            raise _WireError(message, code, request_id) from exc

    async def get_symbols(self):
        return (await self.command("GET_SYMBOLS", {"all": True}))["symbols"]

    async def get_symbol_info(self, symbol):
        return await self.command("GET_SYMBOL_INFO", {"symbol": symbol})

    async def get_tick(self, symbol):
        return SimpleNamespace(**await self.command("GET_TICK", {"symbol": symbol}))

    async def get_positions(self):
        return (await self.command("GET_POSITIONS"))["positions"]

    async def get_orders(self):
        return (await self.command("GET_ORDERS"))["orders"]

    async def get_rates(self, symbol, timeframe, count):
        return (await self.command("GET_DATA", {"symbol": symbol, "timeframe": timeframe, "count": count}))["rates"]

    async def place_pending_order(self, symbol, order_type, price, volume, stop_loss=None, take_profit=None):
        params = {"symbol": symbol, "type": order_type.value, "price": price, "volume": volume}
        if stop_loss is not None:
            params["sl"] = stop_loss
        if take_profit is not None:
            params["tp"] = take_profit
        data = await self.command("TRADE", params, write=True)
        if data.get("status") != "accepted" or not _normalize_ticket(data.get("ticket")):
            raise _OrderError("Pending order acceptance not verified", "MT5_WRITE_UNCERTAIN")
        return SimpleNamespace(ticket=data["ticket"], price_executed=data["price"],
                               volume_executed=data["volume"])

    async def place_ladder(self, symbol, order_type, orders, progress=None):
        return await self.command("PLACE_LADDER", {"symbol": symbol, "type": order_type.value,
                                  "orders": orders}, write=True, progress=progress)

    async def close_position(self, ticket):
        return SimpleNamespace(**await self.command("CLOSE_POSITION", {"ticket": str(ticket)}, write=True))

    async def modify_position(self, ticket, *, stop_loss=None, take_profit=None):
        p = {"ticket": str(ticket)}
        if stop_loss is not None:
            p["sl"] = stop_loss
        if take_profit is not None:
            p["tp"] = take_profit
        return await self.command("MODIFY_POSITION", p, write=True)

    async def cancel_order(self, ticket):
        return await self.command("CANCEL_ORDER", {"ticket": str(ticket)}, write=True)

    async def cancel_orders(self, tickets):
        return await self.command("CANCEL_ORDERS", {"tickets": [str(t) for t in tickets]}, write=True)

    async def modify_order(self, ticket, *, price=None, stop_loss=None, take_profit=None, volume=None):
        if volume is not None:
            raise _OrderError("MT5 cannot modify pending order volume")
        p = {"ticket": str(ticket)}
        for key, value in (("price", price), ("sl", stop_loss), ("tp", take_profit)):
            if value is not None:
                p[key] = value
        return await self.command("MODIFY_ORDER", p, write=True)


def _with_bridge(creds, operation, fn):
    if not _LISTENER_LOCK.acquire(blocking=False):
        raise _OrderError("Another MT5 request is in flight on this server.", "MT5_BUSY")
    try:
        async def run(bridge):
            raw = await bridge.command("GET_ACCOUNT")
            if str(raw.get("login")) != creds["account_no"]:
                raise _IdentityError("MT5 login mismatch", "ACCOUNT_IDENTITY_MISMATCH")
            return await fn(bridge, raw, True)
        with _InboundSession(creds) as bridge:
            return asyncio.run(run(bridge))
    finally:
        _LISTENER_LOCK.release()


def _fail(operation: str, account: str, code: str, message: str) -> CanonicalResponse:
    return make_failure(
        operation=operation,
        exchange=name,
        account=account,
        code=code,
        message=sanitize_error_message(message),
    )


# Denomination of account money only. Never apply this to symbol prices, lots,
# contract sizes, ticks, or asset quantities.
_ACCOUNT_USD_RATES = {"USD": Decimal("1"), "USC": Decimal("0.01")}


def _money_fields(raw, fields, rate):
    """Retain native money and convert once, with no per-ticket rounding."""
    native, converted = {}, {}
    for key in fields:
        try:
            value = Decimal(str(raw[key]))
            if not value.is_finite():
                raise ValueError
            converted[key] = value * rate
            native[key] = _compact_decimal(value)
        except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
            raise _OrderError(f"Invalid MT5 monetary field {key}", "MT5_READ_FAILED") from exc
    return native, converted


def _execute_balance(creds: Dict[str, Any]) -> CanonicalResponse:
    async def _op(bridge, raw, _verified):
        return raw

    raw = _with_bridge(creds, "balance", _op)
    currency = str(raw.get("currency") or "").strip().upper()
    if not currency:
        raise _OrderError("Account currency unavailable", "MT5_READ_FAILED")
    unit = "USD" if currency in _ACCOUNT_USD_RATES else currency
    fields = ["balance", "equity", "margin", "free_margin"]
    # v3.00 does not currently return a separate realized PnL field.
    if "realized_pnl" in raw:
        fields.append("realized_pnl")
    native, money = _money_fields(raw, fields, _ACCOUNT_USD_RATES.get(currency, Decimal("1")))
    data = {"leverage": raw.get("leverage"), "native_currency": currency,
            "native_amounts": native, "currency": unit,
            "amounts": {k: _compact_decimal(v) for k, v in money.items()}}
    if "realized_pnl" in money:
        data["realized_pnl"] = _dec(money["realized_pnl"])
    return make_success(
        operation="balance",
        exchange=name,
        account=creds["alias"],
        balance=CanonicalBalance(value=_dec(money["balance"]), unit=unit),
        portfolio_summary=CanonicalPortfolioSummary(
            account_value=_dec(money["equity"]),
            withdrawable=_dec(money["free_margin"]),
            margin_used=_dec(money["margin"]),
            total_position_value="0.00",
            unit=unit,
        ),
        data=data,
    )


def _protection_text(value: Any) -> Optional[str]:
    if value in (None, 0, 0.0, "0", ""):
        return None
    return _compact_decimal(value)


def _map_position_leg(row: Any) -> Dict[str, Any]:
    if hasattr(row, "symbol"):
        symbol = str(row.symbol)
        side = str(getattr(row, "order_type", getattr(row, "type", "")) or "").lower()
        volume = getattr(row, "volume", 0)
        open_price = getattr(row, "open_price", 0)
        profit = getattr(row, "profit", 0)
        sl = getattr(row, "stop_loss", getattr(row, "sl", None))
        tp = getattr(row, "take_profit", getattr(row, "tp", None))
        ticket = _normalize_ticket(getattr(row, "ticket", None))
    else:
        symbol = str(row.get("symbol") or "")
        side = str(row.get("type") or row.get("side") or "").lower()
        volume = row.get("volume", 0)
        open_price = row.get("open_price", 0)
        profit = row.get("profit", 0)
        sl = row.get("sl")
        tp = row.get("tp")
        ticket = _normalize_ticket(row.get("ticket"))
    contract = _info_dec(row, "contract_size") if isinstance(row, dict) else None
    if contract is None or contract <= 0:
        raise _OrderError("Position contract size unavailable", "SYMBOL_INFO_UNAVAILABLE")
    volume = _as_decimal(volume) * contract
    if side in {"buy", "long"}:
        side = "long"
    elif side in {"sell", "short"}:
        side = "short"
    return {
        "ticket": ticket,
        "symbol": symbol,
        "side": side,
        "volume": _as_decimal(volume),
        "open_price": _as_decimal(open_price),
        "profit": _as_decimal(profit),
        "currency": str(row.get("currency") or "") if isinstance(row,dict) else "",
        "tp": _protection_text(tp),
        "sl": _protection_text(sl),
        "size": _compact_decimal(volume),
        "entry_price": _compact_decimal(open_price),
        "pnl": _dec(profit, 2),
    }


def _aggregate_positions(rows: List[Any]) -> Tuple[List[CanonicalPosition], List[Dict[str, Any]], List[Any]]:
    grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    legs: List[Dict[str, Any]] = []
    tickets: List[Any] = []
    for row in rows:
        leg = _map_position_leg(row)
        tickets.append(leg["ticket"])
        public = {k: v for k, v in leg.items() if k not in {"volume", "open_price", "profit"}}
        if isinstance(row, dict) and "native_amounts" in row:
            public["native_currency"] = row["native_currency"]
            public["native_amounts"] = row["native_amounts"]
            if "swap" in row:
                public["swap_usd"] = _compact_decimal(row["swap"])
        legs.append(public)
        grouped.setdefault((leg["symbol"], leg["side"]), []).append(leg)

    positions: List[CanonicalPosition] = []
    for (symbol, side), items in grouped.items():
        total_vol = sum((item["volume"] for item in items), Decimal("0"))
        notional = sum((item["volume"] * item["open_price"] for item in items), Decimal("0"))
        vwap = (notional / total_vol) if total_vol else Decimal("0")
        prices = [item["open_price"] for item in items]
        pnl = sum((item["profit"] for item in items), Decimal("0"))
        tp_values = {item["tp"] for item in items}
        sl_values = {item["sl"] for item in items}
        positions.append(
            CanonicalPosition(
                symbol=symbol,
                side=side,
                size=_compact_decimal(total_vol),
                entry_price=_compact_decimal(vwap),
                pnl=_dec(pnl, 2),
                pnl_usd=_dec(pnl, 2) if all(item.get("currency") == "USD" for item in items) else None,
                tp=next(iter(tp_values)) if len(tp_values) == 1 else None,
                sl=next(iter(sl_values)) if len(sl_values) == 1 else None,
                tp_count=sum(item["tp"] is not None for item in items),
                sl_count=sum(item["sl"] is not None for item in items),
                exchange_instrument=symbol,
                count=len(items),
                min_price=_compact_decimal(min(prices)) if prices else None,
                max_price=_compact_decimal(max(prices)) if prices else None,
                tickets=[item["ticket"] for item in items],
            )
        )
    return positions, legs, tickets


def _pending_side_and_type(raw_type: Any) -> Tuple[str, str]:
    text = str(raw_type or "").strip().upper()
    if "BUY" in text:
        side = "buy"
    elif "SELL" in text:
        side = "sell"
    else:
        side = text.lower() or "buy"
    if "STOP_LIMIT" in text:
        display = "STOP_LIMIT"
    elif "LIMIT" in text:
        display = "LIMIT"
    elif "STOP" in text:
        display = "STOP"
    else:
        display = text or "LIMIT"
    return side, display


def _map_pending_row(row: Any) -> Dict[str, Any]:
    if isinstance(row, dict):
        ticket = _normalize_ticket(row.get("ticket"))
        symbol = str(row.get("symbol") or "")
        raw_type = row.get("type") or row.get("order_type") or ""
        volume = _as_decimal(row.get("volume") or 0)
        price = _as_decimal(row.get("price") or row.get("open_price") or 0)
    else:
        ticket = _normalize_ticket(getattr(row, "ticket", None))
        symbol = str(getattr(row, "symbol", "") or "")
        raw_type = getattr(row, "order_type", None) or getattr(row, "type", "") or ""
        volume = _as_decimal(getattr(row, "volume", 0))
        price = _as_decimal(getattr(row, "price", None) or getattr(row, "open_price", 0) or 0)
    contract = _info_dec(row, "contract_size") if isinstance(row, dict) else None
    if contract is None or contract <= 0:
        raise _OrderError("Order contract size unavailable", "SYMBOL_INFO_UNAVAILABLE")
    volume *= contract
    side, display = _pending_side_and_type(raw_type)
    return {
        "ticket": ticket,
        "symbol": symbol,
        "side": side,
        "display_type": display,
        "volume": volume,
        "price": price,
        "size": _compact_decimal(volume),
        "entry_price": _compact_decimal(price),
    }


def _aggregate_orders(rows: List[Any]) -> Tuple[List[CanonicalOrderGroup], List[Dict[str, Any]]]:
    grouped: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    legs: List[Dict[str, Any]] = []
    for row in rows:
        leg = _map_pending_row(row)
        public = {k: v for k, v in leg.items() if k not in {"volume", "price"}}
        legs.append(public)
        grouped.setdefault((leg["symbol"], leg["side"], leg["display_type"]), []).append(leg)
    groups: List[CanonicalOrderGroup] = []
    for (symbol, side, display_type), items in grouped.items():
        total_vol = sum((item["volume"] for item in items), Decimal("0"))
        notional = sum((item["volume"] * item["price"] for item in items), Decimal("0"))
        vwap = (notional / total_vol) if total_vol else Decimal("0")
        prices = [item["price"] for item in items]
        types = {item["display_type"] for item in items}
        groups.append(
            CanonicalOrderGroup(
                symbol=symbol,
                side=side,
                order_count=len(items),
                total_size=_compact_decimal(total_vol),
                vwap=_compact_decimal(vwap),
                min_price=_compact_decimal(min(prices)) if prices else "0",
                max_price=_compact_decimal(max(prices)) if prices else "0",
                classification="entry_limit" if display_type=="LIMIT" else "other",
                display_type=display_type,
                order_ids=[item["ticket"] for item in items],
                exchange_instrument=symbol,
            )
        )
    return groups, legs


async def _usd_rate(bridge, currency):
    currency = str(currency).strip().upper()
    if currency in _ACCOUNT_USD_RATES:
        return _ACCOUNT_USD_RATES[currency]
    if len(currency) != 3 or not currency.isalpha():
        raise _OrderError("No verified USD conversion for account currency", "PNL_CURRENCY_UNAVAILABLE")
    symbols = await bridge.get_symbols()
    for pair in (currency + "USD", "USD" + currency):
        hits = sorted((s for s in symbols if str(s).upper().startswith(pair)),
                      key=lambda x: (str(x).upper() != pair, len(x), x))
        for symbol in hits[:10]:
            try:
                info = await bridge.get_symbol_info(symbol)
                base = str(info.get("currency_base") or "").upper()
                quote = str(info.get("currency_profit") or "").upper()
                bid, ask = _info_dec(info, "bid"), _info_dec(info, "ask")
                if not bid or not ask or not 0 < bid <= ask:
                    continue
                mid = (bid + ask) / 2
                if (base, quote) == (currency, "USD"):
                    return mid
                if (base, quote) == ("USD", currency):
                    return 1 / mid
            except Exception:
                continue
    raise _OrderError("No verified broker FX quote for " + currency + "/USD", "PNL_CURRENCY_UNAVAILABLE")


def _execute_positions(creds: Dict[str, Any], operation: str) -> CanonicalResponse:
    async def _op(bridge, _raw, _verified):
        positions = await bridge.get_positions()
        orders = await bridge.get_orders()
        currency = str(_raw.get("currency") or "").strip().upper()
        rate = await _usd_rate(bridge, currency) if positions else Decimal("1")
        converted = []
        for row in positions:
            if str(row.get("currency") or "").strip().upper() != currency:
                raise _OrderError("Position currency mismatch", "PNL_CURRENCY_UNAVAILABLE")
            fields = ["profit"] + (["swap"] if "swap" in row else [])
            native, amounts = _money_fields(row, fields, rate)
            # MT5 reports swap separately. Keep it separate from floating profit.
            converted.append(dict(row, **amounts, native_amounts=native,
                                  native_currency=currency, currency="USD"))
        return converted, orders

    rows, pending = _with_bridge(creds, operation, _op)
    positions, legs, tickets = _aggregate_positions(list(rows or []))
    pending_rows = list(pending or [])
    order_groups, order_legs = _aggregate_orders(pending_rows)
    pending_list = []
    for row in pending_rows:
        mapped = _map_pending_row(row)
        pending_list.append(
            {
                "ticket": mapped["ticket"],
                "symbol": mapped["symbol"],
                "type": mapped["display_type"],
                "side": mapped["side"],
                "volume": mapped["size"],
                "price": mapped["entry_price"],
                "size": mapped["size"],
                "entry_price": mapped["entry_price"],
            }
        )
    return make_success(
        operation=operation,
        exchange=name,
        account=creds["alias"],
        positions=positions,
        open_order_count=len(pending_list),
        order_groups=order_groups,
        data={
            "position_tickets": tickets,
            "position_legs": legs,
            "pending_orders": pending_list,
            "order_legs": order_legs,
        },
    )


def _execute_list_instruments(creds: Dict[str, Any]) -> CanonicalResponse:
    async def _op(bridge, _raw, _verified):
        return await bridge.get_symbols()

    symbols = _with_bridge(creds, "list_instruments", _op) or []
    items = []
    for sym in symbols:
        text = str(sym)
        items.append(
            {
                "symbol": text,
                "native_symbol": text,
                "display_name": text,
            }
        )
    return make_success(
        operation="list_instruments",
        exchange=name,
        account=creds["alias"],
        data={"instruments": items, "count": len(items)},
    )


async def _quote_candidate(bridge: Any, symbol: str) -> Dict[str, Any]:
    row: Dict[str, Any] = {"symbol": symbol, "native_symbol": symbol}
    try:
        tick = await bridge.get_tick(symbol)
        bid = _tick_price(tick, "bid")
        ask = _tick_price(tick, "ask")
        if bid > 0:
            row["bid"] = _compact_decimal(bid)
        if ask > 0:
            row["ask"] = _compact_decimal(ask)
        if bid > 0 and ask > 0:
            row["price"] = _compact_decimal((bid + ask) / Decimal("2"))
        elif ask > 0:
            row["price"] = _compact_decimal(ask)
        elif bid > 0:
            row["price"] = _compact_decimal(bid)
    except Exception as exc:  # noqa: BLE001
        logger.debug("GET_TICK skipped for %s: %s", symbol, exc)
    try:
        info = await bridge.get_symbol_info(symbol)
        if isinstance(info, dict):
            contract = _info_dec(info, "contract_size")
            step = _info_dec(info, "volume_step")
            vmin = _info_dec(info, "volume_min")
            vmax = _info_dec(info, "volume_max")
            vlimit = _info_dec(info, "volume_limit")
            tick = _info_dec(info, "tick_size") or _info_dec(info, "point")
            if contract is not None:
                row["contract_size"] = _compact_decimal(contract)
            if step is not None:
                row["volume_step"] = _compact_decimal(step)
            if vmin is not None:
                row["volume_min"] = _compact_decimal(vmin)
            if vmax is not None:
                row["volume_max"] = _compact_decimal(vmax)
            if "volume_limit" in info:
                row["volume_limit"] = _compact_decimal(vlimit) if vlimit is not None else "0"
            if tick is not None:
                row["tick_size"] = _compact_decimal(tick)
            base = str(info.get("currency_base") or "").strip()
            if base:
                row["currency_base"] = base
            row["digits"] = info.get("digits")
            row["stops_level"] = info.get("stops_level")
            row["_info"] = info
    except Exception as exc:  # noqa: BLE001
        logger.debug("GET_SYMBOL_INFO skipped for %s: %s", symbol, exc)
    return row


def _execute_resolve_instrument(creds: Dict[str, Any], request: Dict[str, Any]) -> CanonicalResponse:
    requested = str(request.get("symbol") or request.get("instrument") or "").strip()
    if not requested:
        return _fail("resolve_instrument", creds["alias"], "MISSING_SYMBOL", "Symbol is required.")
    mapped = _resolve_symbol(creds, requested)
    mapped = mapped if mapped and mapped.upper() != requested.upper() else ""

    async def _op(bridge, _raw, _verified):
        symbols = [str(s) for s in (await bridge.get_symbols() or [])]
        match, candidates = _match_broker_symbols(requested, symbols, mapped)
        names = list(candidates or ([] if not match else [match]))
        quoted = []
        for name in names[:12]:
            quoted.append(await _quote_candidate(bridge, name))
        info = {}
        if match:
            for row in quoted:
                if row.get("symbol") == match:
                    info = row.get("_info") or {}
                    break
        return {"match": match, "candidates": quoted, "info": info}

    try:
        payload = _with_bridge(creds, "resolve_instrument", _op)
    except Exception as exc:  # noqa: BLE001
        return _fail("resolve_instrument", creds["alias"], "MT5_ERROR", sanitize_error_message(str(exc)))
    match = payload.get("match")
    quoted = [row for row in (payload.get("candidates") or []) if isinstance(row, dict) and row.get("symbol")]
    for row in quoted:
        row.pop("_info", None)
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    if match is None:
        if len(quoted) > 1:
            return make_failure(
                operation="resolve_instrument",
                exchange=name,
                account=creds["alias"],
                code="INSTRUMENT_AMBIGUOUS",
                message=sanitize_error_message(f"Symbol {requested} matches multiple broker symbols."),
                data={"candidates": quoted},
            )
        if len(quoted) == 1:
            match = quoted[0]["symbol"]
        else:
            return _fail(
                "resolve_instrument",
                creds["alias"],
                "INSTRUMENT_NOT_FOUND",
                f"Symbol {requested} is not in Market Watch.",
            )
    contract = _info_dec(info, "contract_size") if info else None
    if contract is None:
        for row in quoted:
            if row.get("symbol") == match and row.get("contract_size"):
                try:
                    contract = Decimal(str(row["contract_size"]))
                except Exception:
                    contract = None
                break
    step = _info_dec(info, "volume_step") if info else None
    vmin = _info_dec(info, "volume_min") if info else None
    tick = (_info_dec(info, "tick_size") or _info_dec(info, "point")) if info else None
    base = str(info.get("currency_base") or "").upper() or None
    quote = str(info.get("currency_profit") or "").upper()
    pair = quote and re.fullmatch(r"([A-Z0-9]+?)[/_-]?" + re.escape(quote)
                                  + _MT5_SUFFIX + "?", match.upper())
    if pair:
        base = pair.group(1)
    else:
        quote = None
    instrument = CanonicalInstrument(
        requested_symbol=requested,
        symbol=str(match),
        display_name=str(match),
        native_symbol=str(match),
        display_symbol=requested,
        base=base,
        quote=quote,
        market_type="cfd",
        price_increment=_compact_decimal(tick) if tick and tick > 0 else None,
        size_increment=_compact_decimal(step * contract) if step and contract and step > 0 and contract > 0 else None,
        minimum_size=_compact_decimal(vmin * contract) if vmin and contract and vmin > 0 and contract > 0 else None,
    )
    data = {
        "contract_size": str(contract) if contract is not None else None,
        "volume_min": str(vmin) if vmin is not None else None,
        "volume_max": str(_info_dec(info, "volume_max")) if info and _info_dec(info, "volume_max") is not None else None,
        "volume_limit": str(_info_dec(info, "volume_limit")) if info and "volume_limit" in info else None,
        "volume_step": str(step) if step is not None else None,
        "digits": (info or {}).get("digits"),
        "tick_size": str(tick) if tick is not None else None,
        "stops_level": (info or {}).get("stops_level"),
        "currency_base": base,
        "broker_currency_base": info.get("currency_base"),
        "candidates": quoted,
    }
    for row in quoted:
        if row.get("symbol") == match:
            for key in ("bid", "ask", "price", "contract_size", "volume_step", "volume_min", "tick_size"):
                if row.get(key) not in (None, "") and data.get(key) in (None, ""):
                    data[key] = row.get(key)
            break
    return make_success(
        operation="resolve_instrument",
        exchange=name,
        account=creds["alias"],
        instrument=instrument,
        data=data,
    )


def _execute_market_price(creds: Dict[str, Any], request: Dict[str, Any]) -> CanonicalResponse:
    requested = str(request.get("symbol") or request.get("instrument") or "").strip()
    if not requested:
        return _fail("market_price", creds["alias"], "MISSING_SYMBOL", "Symbol is required.")
    async def _op(bridge, _raw, _verified):
        native = await _native_for_request(bridge, creds, requested)
        return native, await bridge.get_tick(native)

    native, tick = _with_bridge(creds, "market_price", _op)
    bid, ask = tick.bid, tick.ask
    last = getattr(tick, "last", None)
    b, x = _as_decimal(bid), _as_decimal(ask)
    if not b.is_finite() or not x.is_finite() or not 0 < b <= x:
        return _fail("market_price", creds["alias"], "MARKET_PRICE_UNAVAILABLE",
                     f"No valid bid/ask for {native}.")
    price = _compact_decimal((b + x) / 2)
    snapshot = CanonicalMarketPrice(
        requested_symbol=requested,
        market=native,
        symbol=native,
        display_name=native,
        native_symbol=native,
        price=price,
        mark_price=price,
        last_external_price=_compact_decimal(last) if last not in (None, 0, 0.0) else None,
    )
    return make_success(
        operation="market_price",
        exchange=name,
        account=creds["alias"],
        market_price=snapshot,
        data={"bid": bid, "ask": ask},
    )


def _execute_candles(creds: Dict[str, Any], request: Dict[str, Any]) -> CanonicalResponse:
    requested = str(request.get("symbol") or request.get("instrument") or "").strip()
    if not requested:
        return _fail("candles", creds["alias"], "MISSING_SYMBOL", "Symbol is required.")
    tf_raw = str(request.get("timeframe") or request.get("tf") or "H1").strip().lower()
    tf_name = _TF_MAP.get(tf_raw, tf_raw.upper())
    try:
        limit = int(request.get("limit") or request.get("count") or 100)
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(limit, 1000))

    async def _op(bridge, _raw, _verified):
        native = await _native_for_request(bridge, creds, requested)
        return native, await bridge.get_rates(native, tf_name, limit)

    native, rates = _with_bridge(creds, "candles", _op)
    candles = []
    for row in rates:
        if not isinstance(row, dict):
            continue
        candles.append(
            {
                "time": row.get("time") or row.get("timestamp"),
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "close": row.get("close"),
                "volume": row.get("tick_volume") or row.get("volume"),
            }
        )
    return make_success(
        operation="candles",
        exchange=name,
        account=creds["alias"],
        data={"candles": candles, "symbol": native, "timeframe": tf_name},
    )


def _order_type_from_request(request: Dict[str, Any]):

    raw = str(request.get("order_type") or request.get("type") or "limit").strip().upper()
    side = str(request.get("side") or "").strip().lower()
    if raw in {"MARKET", "STOP", "BUY", "SELL", "BUY_STOP", "SELL_STOP"}:
        raise ValueError("Only LIMIT orders are supported.")
    if raw not in {"", "LIMIT", "BUY_LIMIT", "SELL_LIMIT"}:
        raise ValueError(f"Unsupported order type {raw}/{side}")
    if side in {"buy", "long"} and raw != "SELL_LIMIT":
        return OrderType.BUY_LIMIT
    if side in {"sell", "short"} and raw != "BUY_LIMIT":
        return OrderType.SELL_LIMIT
    raise ValueError(f"Unsupported order type {raw}/{side}")


def _tick_price(tick: Any, field: str) -> Decimal:
    if isinstance(tick, dict):
        raw = tick.get(field)
    else:
        raw = getattr(tick, field, None)
    return _as_decimal(raw)


def _execute_new_order(creds: Dict[str, Any], request: Dict[str, Any]) -> CanonicalResponse:
    requested = str(request.get("symbol") or "").strip()
    if not requested:
        return _fail("new_order", creds["alias"], "MISSING_SYMBOL", "Symbol is required.")
    try:
        token_qty = Decimal(str(request.get("volume") or request.get("size") or request.get("qty") or "0"))
    except Exception:
        token_qty = Decimal("0")
    if token_qty <= 0:
        return _fail("new_order", creds["alias"], "INVALID_VOLUME", "Volume must be positive.")
    try:
        order_type = _order_type_from_request(request)
    except ValueError as exc:
        return _fail("new_order", creds["alias"], "INVALID_ORDER_TYPE", str(exc))
    price_raw = request.get("price")
    if price_raw in (None, "", 0, 0.0):
        return _fail("new_order", creds["alias"], "MISSING_PRICE", "LIMIT orders require a price.")
    try:
        limit_price = Decimal(str(price_raw))
    except Exception:
        return _fail("new_order", creds["alias"], "INVALID_PRICE", "Price must be positive.")
    if limit_price <= 0:
        return _fail("new_order", creds["alias"], "INVALID_PRICE", "Price must be positive.")
    side = str(request.get("side") or "").strip().lower()
    if side in {"long"}:
        side = "buy"
    elif side in {"short"}:
        side = "sell"
    sl = request.get("sl") or request.get("stop_loss")
    tp = request.get("tp") or request.get("take_profit")
    mapped = _resolve_symbol(creds, requested)
    mapped = mapped if mapped and mapped.upper() != requested.upper() else ""

    async def _op(bridge, _raw, _verified):
        symbols = [str(s) for s in (await bridge.get_symbols() or [])]
        match, candidates = _match_broker_symbols(requested, symbols, mapped)
        if match is None:
            if len(candidates) > 1:
                raise _OrderError(
                    f"Symbol {requested} matches multiple broker symbols: {', '.join(candidates)}.",
                    "INSTRUMENT_AMBIGUOUS",
                )
            raise _OrderError(f"Symbol {requested} is not in Market Watch.", "INSTRUMENT_NOT_FOUND")
        try:
            info = await bridge.get_symbol_info(match)
        except Exception as exc:  # noqa: BLE001
            raise _OrderError(
                "GET_SYMBOL_INFO is required to size LIMIT orders. Recompile the EA with GET_SYMBOL_INFO.",
                "SYMBOL_INFO_UNAVAILABLE",
            ) from exc
        if not isinstance(info, dict) or _info_dec(info, "contract_size") in (None, Decimal("0")):
            raise _OrderError(
                "Broker contract size is unavailable; cannot convert token volume to lots.",
                "SYMBOL_INFO_UNAVAILABLE",
            )
        tick = await bridge.get_tick(match)
        bid = _tick_price(tick, "bid")
        ask = _tick_price(tick, "ask")
        lots = _token_qty_to_lots(token_qty, info)
        _validate_limit_price(side, limit_price, info, bid, ask)
        sl_f = float(sl) if sl not in (None, "") else None
        tp_f = float(tp) if tp not in (None, "") else None
        result = await bridge.place_pending_order(
            match,
            order_type,
            float(limit_price),
            float(lots),
            stop_loss=sl_f,
            take_profit=tp_f,
        )
        return {"result": result, "native": match, "lots": lots, "bid": bid, "ask": ask}

    try:
        payload = _with_bridge(creds, "new_order", _op)
    except _WireError:
        raise
    except _OrderError as exc:
        return _fail("new_order", creds["alias"], exc.code, str(exc))
    result = payload["result"]
    native = payload["native"]
    lots = payload["lots"]
    submitted_price = _compact_decimal(getattr(result, "price_executed", limit_price))
    return make_success(
        operation="new_order",
        exchange=name,
        account=creds["alias"],
        order=CanonicalOrderResult(
            symbol=native,
            side=side,
            order_type=order_type.value.lower(),
            requested_volume=_compact_decimal(token_qty),
            requested_price=_compact_decimal(limit_price),
            submitted_volume=_compact_decimal(token_qty),
            submitted_price=submitted_price,
            verified=True,
            status="success",
            exchange_order_id=getattr(result, "ticket", None),
        ),
        data={"lots": _compact_decimal(lots), "bid": _compact_decimal(payload["bid"]), "ask": _compact_decimal(payload["ask"])},
    )



def _mt5_ladder_constraint_snapshot(
    creds, requested, native, info
):
    contract = _info_dec(info, "contract_size")
    step = _info_dec(info, "volume_step")
    vmin = _info_dec(info, "volume_min")
    vmax = _info_dec(info, "volume_max")
    tick = (
        _info_dec(info, "tick_size")
        or _info_dec(info, "point")
    )

    if any(
        value is None
        or not value.is_finite()
        or value <= 0
        for value in (contract, step, vmin, vmax, tick)
    ):
        raise ValueError("SYMBOL_INFO_UNAVAILABLE")

    snapshot = {
        "exchange": name,
        "account": str(creds["alias"]),
        "account_no": creds["account_no"],
        "symbol": str(requested),
        "native_symbol": str(native),
        "contract_size": format(contract, "f"),
        "price_increment": format(tick, "f"),
        "size_increment": format(step * contract, "f"),
        "minimum_size": format(vmin * contract, "f"),
        "maximum_size": format(vmax * contract, "f"),
        "minimum_notional": "0",
        "price_rounding": "nearest",
        "single_order": "start",
        "allow_duplicate_prices": True,
    }
    limit = int(info.get("limit_orders") or 0)
    if limit > 0:
        remaining = max(0, limit - int(info.get("orders_total") or 0))
        snapshot["maximum_orders"] = remaining
        snapshot["max_orders"] = remaining
    return snapshot


def ladder_constraints(request):
    account = str(request.get("account") or "")
    creds = _lookup_account(account)

    if creds is None:
        raise ValueError("ACCOUNT_NOT_FOUND")

    requested = str(request.get("symbol") or "").strip()

    if not requested:
        raise ValueError("MISSING_SYMBOL")

    mapped = _resolve_symbol(creds, requested)
    mapped = (
        mapped
        if mapped and mapped.upper() != requested.upper()
        else ""
    )

    async def _op(bridge, _raw, _verified):
        symbols = [
            str(s)
            for s in (await bridge.get_symbols() or [])
        ]

        match, candidates = _match_broker_symbols(
            requested, symbols, mapped
        )

        if match is None:
            raise ValueError(
                "INSTRUMENT_AMBIGUOUS"
                if len(candidates) > 1
                else "INSTRUMENT_NOT_FOUND"
            )

        info = await bridge.get_symbol_info(match)

        if not isinstance(info, dict):
            raise ValueError("SYMBOL_INFO_UNAVAILABLE")

        return _mt5_ladder_constraint_snapshot(
            creds, requested, match, info
        )

    return _with_bridge(creds, "plan_ladder", _op)


def _execute_ladder(creds: Dict[str, Any], request: Dict[str, Any]) -> CanonicalResponse:
    """Encode the sealed children before opening a listener. Never replan on execution."""
    from plugins.trade.ladder_math import confirmed_futures_children

    try:
        plan = request.get("confirmed_plan")
        if not isinstance(plan, dict) or not isinstance(plan.get("instrument"), dict):
            raise ValueError("Missing confirmed MT5 instrument")
        instrument = plan["instrument"]
        routed = dict(request)
        routed.setdefault("exchange", name)
        routed.setdefault("account", creds["alias"])
        if (str(routed["exchange"]).lower() != name
                or str(instrument.get("exchange", "")).lower() != name
                or str(instrument.get("account", "")).lower() != creds["alias"]
                or str(instrument.get("account_no", creds["account_no"])) != creds["account_no"]):
            raise ValueError("Confirmed MT5 account changed")
        native = instrument.get("native_symbol")
        if not isinstance(native, str) or not native.strip():
            raise ValueError("Missing confirmed broker symbol")
        requested = str(request.get("symbol") or "").strip().upper()
        if not requested or requested not in {str(instrument["symbol"]).upper(), native.upper()}:
            raise ValueError("Confirmed symbol changed")
        order_type = _order_type_from_request(request)
        side = "buy" if order_type == OrderType.BUY_LIMIT else "sell"
        prices, sizes = confirmed_futures_children(plan, routed, instrument)
        count = int(request["order_count"])
        contract = Decimal(str(instrument["contract_size"]))
        requested_size = Decimal(str(request.get("total_volume") or request.get("volume")))
        if (not contract.is_finite() or contract <= 0 or not requested_size.is_finite()
                or requested_size <= 0 or count <= 0 or len(prices) != count or len(sizes) != count):
            raise ValueError("Missing quantity, contract size or confirmed children")
        orders = []
        for price, size in zip(prices, sizes):
            if not price.is_finite() or price <= 0 or not size.is_finite() or size <= 0:
                raise ValueError("Invalid confirmed child")
            lots = size / contract
            if (lots * contract != size or Decimal(str(float(lots))) != lots
                    or Decimal(str(float(price))) != price):
                raise ValueError("Cannot encode confirmed price or size without rounding")
            orders.append({"price": float(price), "volume": float(lots)})
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        return _fail("ladder", creds["alias"], "INVALID_LADDER_PLAN", str(exc))

    def progress(frame):
        from plugins.trade.ladder_progress import emit_progress
        emit_progress(request.get("on_progress"), status="submitting",
                      placed=int(frame.get("accepted", 0)), total=count)

    async def submit(bridge, _raw, _verified):
        return await bridge.place_ladder(native, order_type, orders, progress)

    try:
        result = _with_bridge(creds, "ladder", submit)
    except _WireError as exc:
        if exc.code != "MT5_WRITE_UNCERTAIN":
            raise
        result = {"_request_id": exc.request_id, "results": [], "reason": str(exc)}

    # A missing reply never proves rejection. Do not retry a write automatically.
    rows = result.get("results")
    if not isinstance(rows, list) or len(rows) != count:
        rows = [{} for _ in orders]
    ok, failed, seen = [], [], set()
    submitted, notional = Decimal(0), Decimal(0)
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or row.get("index") != i:
            row = {}
        ticket = _normalize_ticket(row.get("ticket"))
        status = row.get("status")
        detail = {"index": i, "price": _compact_decimal(prices[i]), "size": _compact_decimal(sizes[i])}
        if (status == "accepted" and ticket and ticket not in seen
                and row.get("retcode") in (10008, 10009)
                and row.get("price") == orders[i]["price"] and row.get("volume") == orders[i]["volume"]):
            seen.add(ticket)
            ok.append(dict(detail, ticket=ticket))
            submitted += sizes[i]
            notional += prices[i] * sizes[i]
        else:
            if status not in ("rejected", "not_attempted", "uncertain"):
                status = "uncertain"
            failed.append(dict(detail, status=status, retcode=row.get("retcode"),
                               error=sanitize_error_message(str(row.get("message") or result.get("reason")
                                                                or "Unverified acknowledgement"))))
    uncertain = sum(r["status"] == "uncertain" for r in failed)
    summary = CanonicalLadderResult(
        symbol=native, side=side,
        distribution=str(request.get("distribution") or "half_gaussian"),
        requested_order_count=count, submitted_order_count=len(ok),
        requested_volume=_compact_decimal(requested_size),
        submitted_volume=_compact_decimal(submitted), batch_count=0,
        verified=not failed, partial=bool(ok and failed),
        status="success" if not failed else ("partial" if ok else "failed"),
        accepted_child_count=len(ok), uncertain_child_count=uncertain,
        rejected_child_count=sum(r["status"] == "rejected" for r in failed),
        not_attempted_child_count=sum(r["status"] == "not_attempted" for r in failed),
        omitted_order_count=len(failed) or None,
        child_order_ids=[r["ticket"] for r in ok],
        exchange_reason=("Uncertain result. Reconcile before retry." if uncertain else
                         "; ".join(dict.fromkeys(r["error"] for r in failed))[:400] or None),
    )
    data = {"ok": ok, "failed": failed, "request_id": result["_request_id"],
            "vwap": _compact_decimal(notional / submitted) if submitted else None}
    response = dict(operation="ladder", exchange=name, account=creds["alias"], ladder=summary, data=data)
    if not ok or uncertain:
        return make_failure(**response,
                            code="MT5_WRITE_UNCERTAIN" if uncertain else "LADDER_SUBMIT_FAILED",
                            message=(f"{len(ok)} accepted, {uncertain} uncertain. Reconcile request "
                                     f"{result['_request_id']} before retry." if uncertain else
                                     "No ladder orders accepted."))
    return make_success(**response)


def _execute_close_position(creds: Dict[str, Any], request: Dict[str, Any]) -> CanonicalResponse:
    expected = _tickets_from_request(request)
    single = _normalize_ticket(request.get("ticket") or request.get("exchange_order_id"))
    if request.get("volume") not in (None, "") or request.get("size") not in (None, ""):
        return _fail("close_position", creds["alias"], "NOT_IMPLEMENTED", "Partial aggregate closure requires a separate confirmed allocation.")
    symbol = str(request.get("symbol") or "").strip()
    side = str(request.get("side") or "").strip().lower()
    if expected:
        return _execute_group_position_op(creds, "close_position", expected, symbol, side, None)
    if single in (None, ""):
        return _fail("close_position", creds["alias"], "MISSING_TICKET", "Ticket is required.")

    async def _op(bridge, _raw, _verified):
        return await bridge.close_position(single)

    result = _with_bridge(creds, "close_position", _op)
    return make_success(
        operation="close_position",
        exchange=name,
        account=creds["alias"],
        position_action=CanonicalPositionActionResult(
            operation="close_position",
            symbol=symbol or "",
            verified=True,
            price=_dec(getattr(result, "close_price", None), 5) if getattr(result, "close_price", None) is not None else None,
            removed=True,
            status="success",
        ),
    )


def _ticket_from_request(request: Dict[str, Any]) -> Any:
    return request.get("ticket") or request.get("exchange_order_id")


def _tickets_from_request(request: Dict[str, Any]) -> List[str]:
    raw = request.get("tickets") or request.get("order_ids") or []
    if isinstance(raw, (str, int)):
        raw = [raw]
    out = [_normalize_ticket(item) for item in raw]
    if any(item is None for item in out) or len(set(out)) != len(out):
        raise _OrderError("Invalid or duplicate confirmed position tickets", "INVALID_TICKET")
    return out


def _filter_position_group(rows: List[Any], symbol: str, side: str) -> List[Dict[str, Any]]:
    want_symbol = str(symbol or "").strip()
    want_side = str(side or "").strip().lower()
    if want_side in {"buy", "long"}:
        want_side = "long"
    elif want_side in {"sell", "short"}:
        want_side = "short"
    matched: List[Dict[str, Any]] = []
    for row in rows or []:
        leg = _map_position_leg(row)
        if leg["symbol"] != want_symbol:
            continue
        if leg["side"] != want_side:
            continue
        matched.append(leg)
    return matched


def _execute_group_position_op(
    creds: Dict[str, Any],
    operation: str,
    expected: List[str],
    symbol: str,
    side: str,
    price: Optional[float],
) -> CanonicalResponse:
    if not symbol or side not in {"buy", "sell", "long", "short"}:
        return _fail(operation, creds["alias"], "INVALID_REQUEST", "Symbol and side are required for a group action.")
    expected_set = set(expected)

    async def _op(bridge, _raw, _verified):
        positions = await bridge.get_positions()
        live = _filter_position_group(list(positions or []), symbol, side)
        live_keys = [_normalize_ticket(item["ticket"]) for item in live]
        live_keys = [key for key in live_keys if key]
        if set(live_keys) != expected_set:
            raise _OrderError("Position group changed. Confirm again.", "GROUP_CHANGED")
        ok: List[str] = []
        failed: List[Dict[str, Any]] = []
        for item in live:
            key = _normalize_ticket(item["ticket"])
            try:
                if operation == "close_position":
                    await bridge.close_position(key)
                elif operation == "set_tp":
                    await bridge.modify_position(key, take_profit=price)
                else:
                    await bridge.modify_position(key, stop_loss=price)
                if key:
                    ok.append(key)
            except Exception as exc:  # noqa: BLE001
                failed.append(
                    {
                        "ticket": key,
                        "error": sanitize_error_message(str(exc)),
                        "retcode": getattr(exc, "error_code", None),
                    }
                )
        return {"ok": ok, "failed": failed}

    try:
        payload = _with_bridge(creds, operation, _op)
    except _WireError:
        raise
    except _OrderError as exc:
        return _fail(operation, creds["alias"], exc.code, str(exc))
    ok_n = len(payload.get("ok") or [])
    fail_n = len(payload.get("failed") or [])
    targeted = len(expected)
    verified = fail_n == 0 and ok_n == targeted
    removed = operation != "close_position" and price == 0.0
    reasons = [
        str(item.get("error") or "").strip()
        for item in (payload.get("failed") or [])
        if str(item.get("error") or "").strip()
    ]
    return make_success(
        operation=operation,
        exchange=name,
        account=creds["alias"],
        position_action=CanonicalPositionActionResult(
            operation=operation,
            symbol=symbol,
            verified=verified,
            price=None if removed or price is None else _dec(price, 5),
            removed=removed,
            status="success" if verified else ("partial" if ok_n else "failed"),
        ),
        data={
            "ok_tickets": payload.get("ok") or [],
            "failed": payload.get("failed") or [],
            "targeted": targeted,
            "succeeded": ok_n,
            "failed_count": fail_n,
            "exchange_reason": "; ".join(reasons) if reasons else None,
        },
    )


def _execute_set_tpsl(creds: Dict[str, Any], request: Dict[str, Any], operation: str) -> CanonicalResponse:
    expected = _tickets_from_request(request)
    ticket = _normalize_ticket(_ticket_from_request(request))
    raw_price = request.get("price")
    if raw_price is None:
        raw_price = request.get("tp") if operation == "set_tp" else request.get("sl")
    try:
        if raw_price in (None, ""):
            raise ValueError("Explicit price or zero required")
        value = float(raw_price)
    except (TypeError, ValueError):
        return _fail(operation, creds["alias"], "INVALID_PRICE", "Price must be numeric.")
    symbol = str(request.get("symbol") or "").strip()
    side = str(request.get("side") or "").strip().lower()
    if expected:
        return _execute_group_position_op(creds, operation, expected, symbol, side, value)
    if ticket in (None, ""):
        return _fail(operation, creds["alias"], "MISSING_TICKET", "Ticket is required.")

    async def _op(bridge, _raw, _verified):
        if operation == "set_tp":
            return await bridge.modify_position(ticket, take_profit=value)
        return await bridge.modify_position(ticket, stop_loss=value)

    result = _with_bridge(creds, operation, _op)
    removed = value == 0.0
    return make_success(
        operation=operation,
        exchange=name,
        account=creds["alias"],
        position_action=CanonicalPositionActionResult(
            operation=operation,
            symbol=symbol,
            verified=True,
            price=None if removed else _dec(value, 5),
            removed=removed,
            status="success",
        ),
        data=result if isinstance(result, dict) else {"ticket": ticket},
    )


def _execute_cancel_order(creds: Dict[str, Any], request: Dict[str, Any]) -> CanonicalResponse:
    ticket = _ticket_from_request(request)
    if ticket in (None, ""):
        return _fail("cancel_order", creds["alias"], "MISSING_TICKET", "Ticket is required.")

    async def _op(bridge, _raw, _verified):
        return await bridge.cancel_order(ticket)

    result = _with_bridge(creds, "cancel_order", _op)
    return make_success(
        operation="cancel_order",
        exchange=name,
        account=creds["alias"],
        data=result if isinstance(result, dict) else {"ticket": ticket, "cancelled": True},
    )


def _normalize_ticket(value: Any) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value).strip()
    if not re.fullmatch(r"[0-9]{1,20}", text) or not 0 < int(text) < 2**64:
        return None
    return str(int(text))


def _filter_pending_group(rows: List[Any], symbol: str, side: str) -> List[Dict[str, Any]]:
    want_symbol = str(symbol or "").strip()
    want_side = str(side or "").strip().lower()
    if want_side in {"long"}:
        want_side = "buy"
    elif want_side in {"short"}:
        want_side = "sell"
    matched: List[Dict[str, Any]] = []
    for row in rows or []:
        mapped = _map_pending_row(row)
        if mapped["symbol"] != want_symbol:
            continue
        if mapped["side"] != want_side:
            continue
        matched.append(mapped)
    return matched


def _execute_cancel_orders(creds: Dict[str, Any], request: Dict[str, Any], operation: str) -> CanonicalResponse:
    ticket = _ticket_from_request(request)
    if ticket not in (None, ""):
        return _execute_cancel_order(creds, request)

    symbol = str(request.get("symbol") or "").strip()
    side = str(request.get("side") or "").strip().lower()
    if side in {"long"}:
        side = "buy"
    elif side in {"short"}:
        side = "sell"
    if not symbol or side not in {"buy", "sell"}:
        return _fail(operation, creds["alias"], "INVALID_REQUEST", "Symbol and side are required to cancel a group.")

    raw_tickets = request.get("tickets") or request.get("order_ids") or []
    if isinstance(raw_tickets, (str, int)):
        raw_tickets = [raw_tickets]
    expected = [_normalize_ticket(item) for item in raw_tickets]
    expected = [item for item in expected if item]
    if len(expected) != len(raw_tickets) or len(set(expected)) != len(expected):
        return _fail(operation, creds["alias"], "INVALID_TICKET", "Invalid or duplicate confirmed order tickets.")
    if not expected:
        return _fail(
            operation,
            creds["alias"],
            "MISSING_TICKET",
            "Group cancel requires the confirmed ticket list.",
        )
    expected_set = set(expected)

    async def _op(bridge, _raw, _verified):
        orders = await bridge.get_orders()
        live = _filter_pending_group(list(orders or []), symbol, side)
        # Infer type from confirmed live tickets, not from side alone.
        chosen = [item for item in live if item["ticket"] in expected_set]
        chosen_types = {item["display_type"] for item in chosen}
        if len(chosen_types) == 1:
            live = [item for item in live if item["display_type"] in chosen_types]
        live_keys = [_normalize_ticket(item["ticket"]) for item in live]
        live_keys = [key for key in live_keys if key]
        if set(live_keys) != expected_set:
            raise _OrderError("Pending group changed. Confirm again.", "GROUP_CHANGED")
        result = await bridge.cancel_orders(live_keys)
        fresh = await bridge.get_orders()
        remaining = {_normalize_ticket(row.get("ticket")) for row in fresh}
        cancelled, failed = [], []
        result_rows = result.get("results") or []
        by_ticket = {_normalize_ticket(row.get("ticket")): row for row in result_rows}
        for key in live_keys:
            row = by_ticket.get(key) or {}
            if row.get("status") == "accepted" and key not in remaining:
                cancelled.append(key)
            else:
                failed.append({"ticket": key, "error": str(row.get("message") or "Cancellation unverified"),
                               "retcode": row.get("retcode")})
        return {"cancelled": cancelled, "failed": failed}

    try:
        payload = _with_bridge(creds, operation, _op)
    except _WireError:
        raise
    except _OrderError as exc:
        return _fail(operation, creds["alias"], exc.code, str(exc))
    cancelled = list(payload.get("cancelled") or [])
    failed = list(payload.get("failed") or [])
    targeted = len(expected)
    ok_n = len(cancelled)
    fail_n = len(failed)
    verified = fail_n == 0 and ok_n == targeted
    reasons = [str(item.get("error") or "").strip() for item in failed if str(item.get("error") or "").strip()]
    return make_success(
        operation=operation,
        exchange=name,
        account=creds["alias"],
        cancel_group=CanonicalCancelGroupResult(
            symbol=symbol,
            side=side,
            targeted_order_count=targeted,
            cancelled_order_count=ok_n,
            confirmed_absent_count=ok_n,
            remaining_target_count=fail_n,
            verified=verified,
            partial=ok_n > 0 and fail_n > 0,
            status="success" if verified else ("partial" if ok_n else "failed"),
            requested_cancel_count=targeted,
            verified_cancel_count=ok_n,
            exchange_reason="; ".join(reasons) if reasons else None,
        ),
        data={"cancelled_tickets": cancelled, "failed": failed},
    )


def _execute_modify_order(creds: Dict[str, Any], request: Dict[str, Any]) -> CanonicalResponse:
    ticket = _ticket_from_request(request)
    if ticket in (None, ""):
        return _fail("modify_order", creds["alias"], "MISSING_TICKET", "Ticket is required.")
    price = request.get("price")
    sl = request.get("sl") if "sl" in request else request.get("stop_loss")
    tp = request.get("tp") if "tp" in request else request.get("take_profit")
    volume = request.get("volume")

    async def _op(bridge, _raw, _verified):
        return await bridge.modify_order(
            ticket,
            price=None if price in (None, "") else float(price),
            stop_loss=None if sl in (None, "") else float(sl),
            take_profit=None if tp in (None, "") else float(tp),
            volume=None if volume in (None, "") else float(volume),
        )

    result = _with_bridge(creds, "modify_order", _op)
    return make_success(
        operation="modify_order",
        exchange=name,
        account=creds["alias"],
        data=result if isinstance(result, dict) else {"ticket": ticket},
    )


def execute(request: Dict[str, Any]) -> CanonicalResponse:
    if not isinstance(request, dict):
        return _fail("", "", "INVALID_REQUEST", "Request must be a dict.")
    operation = str(request.get("operation") or "").strip()
    account = str(request.get("account") or "").strip()
    if not operation:
        return _fail("", account, "INVALID_REQUEST", "Missing 'operation'.")
    if not account:
        return _fail(operation, "", "MISSING_ACCOUNT", "Missing 'account'.")
    try:
        creds = _lookup_account(account)
    except _OrderError as exc:
        return _fail(operation, account, exc.code, str(exc))
    if creds is None:
        return _fail(
            operation,
            account,
            "ACCOUNT_NOT_FOUND",
            "Set MT5_<ALIAS>_ACCOUNT in the installation-local .env.",
        )
    unimplemented = {
        "market_immediate": "Not implemented for MT5.",
    }
    if operation in unimplemented:
        return _fail(operation, creds["alias"], "NOT_IMPLEMENTED", unimplemented[operation])
    try:
        if operation == "get_request_status":
            target = str(request.get("request_id") or "")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", target):
                return _fail(operation, creds["alias"], "INVALID_REQUEST", "Request ID required")
            async def _status(bridge, _raw, _verified):
                return await bridge.command("GET_REQUEST_STATUS", {"request_id": target})
            data = _with_bridge(creds, operation, _status)
            return make_success(operation=operation, exchange=name, account=creds["alias"], data=data)
        if operation == "balance":
            return _execute_balance(creds)
        if operation in {"positions_orders", "positions_management"}:
            return _execute_positions(creds, operation)
        if operation == "list_instruments":
            return _execute_list_instruments(creds)
        if operation == "resolve_instrument":
            return _execute_resolve_instrument(creds, request)
        if operation == "market_price":
            return _execute_market_price(creds, request)
        if operation == "candles":
            return _execute_candles(creds, request)
        if operation == "new_order":
            return _execute_new_order(creds, request)
        if operation == "ladder":
            return _execute_ladder(creds, request)
        if operation == "close_position":
            return _execute_close_position(creds, request)
        if operation in {"set_tp", "set_sl"}:
            return _execute_set_tpsl(creds, request, operation)
        if operation == "cancel_order":
            return _execute_cancel_order(creds, request)
        if operation in {"cancel_orders", "cancel_order_group"}:
            return _execute_cancel_orders(creds, request, operation)
        if operation == "modify_order":
            return _execute_modify_order(creds, request)
        if operation in {"open_orders", "list_orders", "pending_orders"}:
            return _execute_positions(creds, "positions_orders")
        return _fail(operation, creds["alias"], "NOT_IMPLEMENTED", "Not implemented yet.")
    except _WireError as exc:
        return make_failure(operation=operation, exchange=name, account=creds["alias"], code=exc.code,
                            message=sanitize_error_message(str(exc)), data={"request_id": exc.request_id})
    except _IdentityError as exc:
        return _fail(operation, creds["alias"], getattr(exc, "code", None) or "ACCOUNT_IDENTITY_UNVERIFIED", str(exc))
    except _OrderError as exc:
        return _fail(operation, creds["alias"], getattr(exc, "code", None) or "INVALID_REQUEST", str(exc))
    except RuntimeError as exc:
        text = str(exc)
        code = "MT5_BUSY" if text.startswith("MT5_BUSY") else "MT5_ERROR"
        return _fail(operation, creds["alias"], code, text)
    except Exception as exc:  # noqa: BLE001
        reason = None
        code_attr = getattr(exc, "error_code", None)
        if code_attr not in (None, 0, ""):
            reason = str(code_attr)
        return make_failure(
            operation=operation,
            exchange=name,
            account=creds["alias"],
            code="MT5_ERROR",
            message=sanitize_error_message(str(exc)),
            exchange_reason=reason,
        )


__all__ = ["name", "list_accounts", "capabilities", "execute"]
