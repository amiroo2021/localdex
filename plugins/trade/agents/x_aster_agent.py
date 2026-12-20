"""Aster Futures V3 agent for LocalDex /trade.

Installation-local credentials:
    ASTER_<ACCOUNT>_USER
    ASTER_<ACCOUNT>_PRIVATE_KEY

The private key must belong to the authorized API wallet.
Ladder prices and quantities are calculated centrally by LadderMath.
"""

from __future__ import annotations

import json
import os
import hashlib
import fcntl

from contextlib import contextmanager
import re
import threading
import time
import urllib.parse
import uuid

from decimal import Decimal
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any, Mapping

import requests

from dotenv import dotenv_values
from eth_account import Account

try:
    from eth_account.messages import encode_typed_data
except ImportError:
    encode_typed_data = None

try:
    from eth_account.messages import encode_structured_data
except ImportError:
    encode_structured_data = None

from paths import env_file, journal_dir, private_directory

from ..canonical import (
    CanonicalPortfolioSummary,
    CanonicalPosition,
    CanonicalOrderGroup,
    CanonicalInstrument,
    CanonicalMarketPrice,
    CanonicalLadderResult,
    CanonicalOrderResult,
    CanonicalCancelGroupResult,
    CanonicalPositionActionResult,
    make_failure,
    make_success,
    normalize_balance,
)

from ..ladder_math import (
    prepare_futures_ladder_plan,
    confirmed_futures_children,
    seal_confirmed_futures_plan,
)


name = "aster"

DEFAULT_API_BASE = "https://fapi.asterdex.com"
API_TIMEOUT_SECONDS = 20

NATIVE_BATCH_SIZE = 5
NATIVE_CANCEL_BATCH_SIZE = 10

ACCOUNT_PATH = "/fapi/v3/accountWithJoinMargin"
BALANCE_PATH = "/fapi/v3/balance"
POSITIONS_PATH = "/fapi/v3/positionRisk"
OPEN_ORDERS_PATH = "/fapi/v3/openOrders"
EXCHANGE_INFO_PATH = "/fapi/v3/exchangeInfo"
POSITION_MODE_PATH = "/fapi/v3/positionSide/dual"
ORDER_PATH = "/fapi/v3/order"
BATCH_ORDER_PATH = "/fapi/v3/batchOrders"
MARK_PRICE_PATH = "/fapi/v3/premiumIndex"

_CREDENTIAL_PATTERN = re.compile(
    r"^ASTER_([A-Z][A-Z0-9_]*)_(USER|PRIVATE_KEY)$"
)

_nonce_lock = threading.Lock()
_last_nonce = 0

_http_local = threading.local()

_metadata_lock = threading.Lock()
_metadata_cache = None
_metadata_expiry = 0.0
_metadata_rate_limits = []

_rate_lock = threading.Lock()
_rate_next = {}
_rate_blocked_until = 0.0

_WRITE_ENDPOINTS = {
    ("POST", ORDER_PATH),
    ("POST", BATCH_ORDER_PATH),
    ("DELETE", ORDER_PATH),
    ("DELETE", BATCH_ORDER_PATH),
}


class AsterAPIError(RuntimeError):
    def __init__(self, code=None, http_status=None):
        self.code = code
        self.http_status = http_status

        known = {
            -5050: "Main wallet deposit required.",
            -4225: "Nonce expired.",
            -4227: "Request deadline exceeded.",
            -1121: "Invalid symbol.",
            -2022: "Reduce-only order rejected.",
        }

        detail = known.get(code, "Aster API request failed.")

        super().__init__(
            f"{detail} code={code}, HTTP={http_status}"
        )


def _combined_aster_env():
    """Only installation-local credentials.

    Retains the existing credential-isolation test contract.
    """
    path = env_file()

    if not path.is_file():
        return {}

    values = dotenv_values(
        path, interpolate=False
    )

    return {
        str(key).upper(): (
            str(key), str(value or ""), "dotenv"
        )
        for key, value in values.items()
        if str(key).upper().startswith("ASTER_")
    }


def _discover_credential_map():
    accounts = {}

    for key, (_, value, _) in _combined_aster_env().items():
        match = _CREDENTIAL_PATTERN.fullmatch(key)

        if not match:
            continue

        alias, field = match.groups()

        accounts.setdefault(
            alias.lower(), {}
        )[field.lower()] = value.strip()

    return {
        alias: fields
        for alias, fields in sorted(accounts.items())
        if fields.get("user")
        and fields.get("private_key")
    }


def list_accounts():
    return sorted(_discover_credential_map())


def capabilities():
    # Keep the runtime read-only until write integration
    # and regression testing are complete.
    return [
        "balance",
        "positions_orders",
        "positions_management",
        "list_instruments",
        "resolve_instrument",
        "market_price",
        "ladder",
        "new_order",
        "market_order",
        "cancel_orders",
        "cancel_order_group",
        "close_position",
        "set_tp",
        "set_sl",
    ]


def _lookup_credentials(account):
    alias = str(account or "").strip().lower()

    fields = _discover_credential_map().get(alias)

    if not fields:
        return None

    try:
        user = Account.from_key(
            fields["private_key"]
        ).address

        wallet = fields["user"]

        if user.lower() == wallet.lower():
            raise ValueError(
                "ASTER_MAIN_WALLET_KEY_FORBIDDEN"
            )

        if not re.fullmatch(
            r"0x[0-9a-fA-F]{40}", wallet
        ):
            raise ValueError()

    except Exception:
        raise ValueError(
            "INVALID_ASTER_CREDENTIALS"
        ) from None

    return {
        "account": alias,
        "user": wallet,
        "private_key": fields["private_key"],
        "signer": user,
    }


def _nonce():
    """Monotonic microsecond nonce within this process."""
    global _last_nonce

    with _nonce_lock:
        current = time.time_ns() // 1000

        _last_nonce = max(
            current, _last_nonce + 1
        )

        return str(_last_nonce)


def _typed_data(message):
    return {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {
                    "name": "verifyingContract",
                    "type": "address",
                },
            ],
            "Message": [
                {"name": "msg", "type": "string"}
            ],
        },
        "primaryType": "Message",
        "domain": {
            "name": "AsterSignTransaction",
            "version": "1",
            "chainId": 1666,
            "verifyingContract":
                "0x0000000000000000000000000000000000000000",
        },
        "message": {"msg": message},
    }


def _sign_message(private_key, message):
    typed = _typed_data(message)

    if encode_typed_data is not None:
        signable = encode_typed_data(
            full_message=typed
        )
    elif encode_structured_data is not None:
        signable = encode_structured_data(typed)
    else:
        raise RuntimeError(
            "ASTER_EIP712_ENCODER_UNAVAILABLE"
        )

    signed = Account.sign_message(
        signable, private_key=private_key
    )

    return "0x" + bytes(signed.signature).hex()


def _signed_form(credentials, params=None):
    """Sign the exact form encoding transmitted to Aster."""

    payload = {
        str(key): str(value)
        for key, value in dict(params or {}).items()
        if value is not None
    }

    reserved = {
        "user", "signer", "nonce", "signature"
    }

    if reserved.intersection(payload):
        raise ValueError(
            "ASTER_RESERVED_AUTH_PARAMETER"
        )

    payload["user"] = credentials["user"]
    payload["nonce"] = _nonce()
    payload["signer"] = credentials["signer"]

    encoded = urllib.parse.urlencode(payload)

    signature = _sign_message(
        credentials["private_key"], encoded
    )

    return (
        encoded
        + "&signature="
        + urllib.parse.quote(signature, safe="")
    )


def _session():
    session = getattr(
        _http_local, "session", None
    )

    if session is None:
        session = requests.Session()

        session.trust_env = False

        session.headers.update({
            "Accept": "application/json",
            "Content-Type":
                "application/x-www-form-urlencoded",
            "User-Agent": "LocalDex-Aster-Futures/3.0",
        })

        _http_local.session = session

    return session


def _safe_response(response):
    status = response.status_code

    if 300 <= status < 400:
        raise AsterAPIError(
            http_status=status
        )

    try:
        payload = response.json()
    except Exception:
        raise AsterAPIError(
            http_status=status
        ) from None

    code = None

    if isinstance(payload, dict):
        try:
            code = int(payload["code"])
        except (KeyError, ValueError, TypeError):
            pass

    if status >= 400 or (
        code is not None and code < 0
    ):
        raise AsterAPIError(
            code=code,
            http_status=status,
        )

    return payload


def _transport(method, path, form=""):
    method = method.upper()

    if not path.startswith("/fapi/v3/"):
        raise ValueError("INVALID_ASTER_API_PATH")

    _check_rate_cooldown()

    url = DEFAULT_API_BASE + path

    kwargs = {
        "timeout": API_TIMEOUT_SECONDS,
        "allow_redirects": False,
    }

    if method == "GET":
        if form:
            url += "?" + form
    else:
        kwargs["data"] = form

    try:
        response = _session().request(
            method, url, **kwargs
        )
    except requests.RequestException:
        # Never return a signed URL or raw HTTP exception.
        raise RuntimeError(
            "ASTER_TRANSPORT_ERROR"
        ) from None

    _observe_rate_headers(response)

    return _safe_response(response)


def _signed_request(
    credentials, method, path, params=None
):
    method = method.upper()

    if method != "GET":
        if (method, path) not in _WRITE_ENDPOINTS:
            raise RuntimeError(
                "ASTER_WRITE_ENDPOINT_FORBIDDEN"
            )

        if not _writes_enabled():
            raise RuntimeError(
                "ASTER_WRITES_DISABLED"
            )

        _pace_write(credentials, method, path, params)

        params = dict(params or {})

        # Bound late execution after a transport timeout.
        params["nonceWindow"] = "15000"

    form = _signed_form(credentials, params)

    return _transport(method, path, form)


def _public_get(path, params=None):
    form = urllib.parse.urlencode(
        dict(params or {})
    )

    return _transport("GET", path, form)


def _decimal(value):
    result = Decimal(str(value))

    if not result.is_finite():
        raise ValueError(
            "INVALID_ASTER_DECIMAL"
        )

    return result


def _format_decimal(value):
    text = format(_decimal(value), "f")

    if "." in text:
        text = text.rstrip("0").rstrip(".")

    return text or "0"


def _symbol_rows(force_refresh=False):
    global _metadata_cache
    global _metadata_expiry
    global _metadata_rate_limits

    with _metadata_lock:
        now = time.monotonic()

        if (
            not force_refresh
            and _metadata_cache is not None
            and now < _metadata_expiry
        ):
            return _metadata_cache

        payload = _public_get(
            EXCHANGE_INFO_PATH
        )

        if not isinstance(payload, dict):
            raise ValueError(
                "ASTER_INVALID_EXCHANGE_INFO"
            )

        rows = payload.get("symbols")

        if not isinstance(rows, list) or not rows:
            raise ValueError(
                "ASTER_SYMBOLS_UNAVAILABLE"
            )

        _metadata_rate_limits = payload.get(
            "rateLimits", []
        )
        _metadata_cache = rows
        _metadata_expiry = (
            time.monotonic() + 30
        )

        return rows


def _find_symbol_row(requested, *, force_refresh=False):
    token = str(
        requested or ""
    ).strip().upper()

    if not token:
        raise ValueError("MISSING_SYMBOL")

    rows = [
        row for row in _symbol_rows(force_refresh=force_refresh)
        if row.get("status") == "TRADING"
        and row.get("contractType") == "PERPETUAL"
    ]

    exact = [
        row for row in rows
        if row.get("symbol") == token
    ]

    if len(exact) == 1:
        return exact[0]

    base_matches = [
        row for row in rows
        if row.get("baseAsset") == token
    ]

    if len(base_matches) == 1:
        return base_matches[0]

    usdt = [
        row for row in base_matches
        if row.get("quoteAsset") == "USDT"
    ]

    if len(usdt) == 1:
        return usdt[0]

    raise ValueError(
        "ASTER_INSTRUMENT_NOT_FOUND_OR_AMBIGUOUS"
    )


def _filter_map(row):
    return {
        item["filterType"]: item
        for item in row.get("filters", [])
        if isinstance(item, dict)
        and item.get("filterType")
    }



def _aster_ladder_constraint_snapshot(row, account):
    filters = _filter_map(row)

    price = filters["PRICE_FILTER"]
    lot = filters["LOT_SIZE"]
    notional = filters["MIN_NOTIONAL"]
    capacity = filters["MAX_NUM_ORDERS"]

    tick = _decimal(price["tickSize"])
    step = _decimal(lot["stepSize"])
    minimum_size = _decimal(lot["minQty"])
    maximum_size = _decimal(lot["maxQty"])
    minimum_price = _decimal(price["minPrice"])
    maximum_price = _decimal(price["maxPrice"])

    if tick <= 0 or step <= 0:
        raise ValueError(
            "ASTER_INVALID_INSTRUMENT_PRECISION"
        )

    if (
        minimum_price % tick != 0
        or minimum_size % step != 0
    ):
        raise ValueError(
            "ASTER_UNSUPPORTED_OFFSET_GRID"
        )

    return {
        "symbol": str(row["symbol"]),
        "account": str(account).lower(),

        "price_increment": _format_decimal(tick),
        "size_increment": _format_decimal(step),

        "minimum_size": _format_decimal(minimum_size),
        "maximum_size": _format_decimal(maximum_size),

        "minimum_notional":
            _format_decimal(notional["notional"]),

        "minimum_limit_price":
            _format_decimal(minimum_price),

        "maximum_limit_price":
            _format_decimal(maximum_price),

        "maximum_orders": int(capacity["limit"]),

        "price_rounding": "nearest",
        "single_order": "midpoint",
        "allow_duplicate_prices": True,
    }




def ladder_constraints(request):
    """Retrieve fresh constraints for the selected instrument.

    Called during planning, not confirmed-plan execution.
    """
    account = str(
        request.get("account") or ""
    ).strip().lower()

    if _lookup_credentials(account) is None:
        raise ValueError("MISSING_CREDENTIALS")

    requested = str(
        request.get("symbol") or ""
    ).strip().upper()

    explicit_native = str(
        request.get("native_symbol")
        or request.get("exchange_instrument")
        or ""
    ).strip().upper()

    row = _find_symbol_row(
        explicit_native or requested,
        force_refresh=True,
    )

    actual_native = str(row["symbol"]).upper()

    if explicit_native and actual_native != explicit_native:
        raise ValueError(
            "ASTER_CONFIRMED_INSTRUMENT_CHANGED"
        )

    if requested not in {
        actual_native,
        str(row.get("baseAsset") or "").upper(),
    }:
        raise ValueError(
            "ASTER_SYMBOL_IDENTITY_MISMATCH"
        )

    snapshot = _aster_ladder_constraint_snapshot(
        row, account
    )

    # Translate Aster's side-dependent price filter into
    # planning-time bounds for the central engine.
    percent = _filter_map(row).get("PERCENT_PRICE")

    side = str(
        request.get("side") or ""
    ).lower()

    if percent and side in {"buy", "sell"}:
        mark, _ = _mark_price(actual_native)

        if side == "buy":
            bound = mark * _decimal(
                percent["multiplierUp"]
            )

            current = _decimal(
                snapshot["maximum_limit_price"]
            )

            snapshot["maximum_limit_price"] = (
                _format_decimal(
                    min(current, bound)
                    if current > 0
                    else bound
                )
            )

        else:
            bound = mark * _decimal(
                percent["multiplierDown"]
            )

            current = _decimal(
                snapshot["minimum_limit_price"]
            )

            snapshot["minimum_limit_price"] = (
                _format_decimal(max(current, bound))
            )

    return snapshot



def _plan_ladder(request):
    routed = dict(request, exchange=name)

    snapshot = ladder_constraints(routed)

    plan = prepare_futures_ladder_plan(
        routed, snapshot
    )

    return finalize_ladder_plan(plan, routed)



def _confirmed_children(request, position_mode):
    """Serialize confirmed children without fetching metadata.

    No price calculation.
    No allocation calculation.
    No second instrument-constraint validation.
    """
    if position_mode not in {"one_way", "hedge"}:
        raise ValueError(
            "ASTER_UNKNOWN_POSITION_MODE"
        )

    routed = dict(request, exchange=name)

    confirmed = routed.get("confirmed_plan")

    if not isinstance(confirmed, dict):
        raise ValueError(
            "CONFIRMED_LADDER_PLAN_REQUIRED"
        )

    snapshot = confirmed.get("instrument")

    if not isinstance(snapshot, dict):
        raise ValueError(
            "ASTER_CONFIRMED_INSTRUMENT_MISSING"
        )

    native = str(
        snapshot.get("symbol") or ""
    ).upper()

    if not native:
        raise ValueError(
            "ASTER_CONFIRMED_INSTRUMENT_MISSING"
        )

    account = str(
        routed.get("account") or ""
    ).lower()

    if str(snapshot.get("account") or "").lower() != account:
        raise ValueError(
            "ASTER_CONFIRMED_ACCOUNT_MISMATCH"
        )

    explicit_native = str(
        routed.get("native_symbol")
        or routed.get("exchange_instrument")
        or ""
    ).upper()

    if explicit_native and explicit_native != native:
        raise ValueError(
            "ASTER_CONFIRMED_INSTRUMENT_CHANGED"
        )

    # The central engine verifies the plan seal and its
    # association with the original confirmed request.
    prices, sizes = confirmed_futures_children(
        confirmed,
        routed,
        snapshot,
    )

    side = str(routed["side"]).upper()

    if side not in {"BUY", "SELL"}:
        raise ValueError("INVALID_SIDE")

    position_side = (
        "BOTH" if position_mode == "one_way"
        else ("LONG" if side == "BUY" else "SHORT")
    )

    return [
        {
            "symbol": native,
            "side": side,
            "positionSide": position_side,
            "type": "LIMIT",
            "timeInForce": "GTC",
            "price": _format_decimal(price),
            "quantity": _format_decimal(size),
            "newClientOrderId":
                "ld-" + uuid.uuid4().hex,
        }
        for price, size in zip(prices, sizes)
    ]


def _json_compact(value):
    return json.dumps(
        value,
        separators=(",", ":"),
        ensure_ascii=True,
    )


def _place_native_batch(credentials, children):
    """One native request, containing 1 to 5 children."""
    if not 1 <= len(children) <= NATIVE_BATCH_SIZE:
        raise ValueError(
            "INVALID_ASTER_BATCH_SIZE"
        )

    return _signed_request(
        credentials,
        "POST",
        BATCH_ORDER_PATH,
        {
            "batchOrders": _json_compact(children)
        },
    )


def _cancel_native_batch(
    credentials, symbol, order_ids
):
    """One native cancellation, containing 1 to 10 IDs."""
    if not (
        1 <= len(order_ids)
        <= NATIVE_CANCEL_BATCH_SIZE
    ):
        raise ValueError(
            "INVALID_ASTER_CANCEL_BATCH_SIZE"
        )

    return _signed_request(
        credentials,
        "DELETE",
        BATCH_ORDER_PATH,
        {
            "symbol": str(symbol),
            "orderIdList": _json_compact([
                int(order_id)
                for order_id in order_ids
            ]),
        },
    )


def _batch_chunks(children):
    for offset in range(
        0, len(children), NATIVE_BATCH_SIZE
    ):
        yield children[
            offset:offset + NATIVE_BATCH_SIZE
        ]


def _fetch_positions(credentials):
    rows = _signed_request(
        credentials, "GET", POSITIONS_PATH
    )

    if not isinstance(rows, list):
        raise ValueError(
            "ASTER_INVALID_POSITIONS_RESPONSE"
        )

    return [
        row for row in rows
        if _decimal(row["positionAmt"]) != 0
    ]


def _fetch_open_orders(credentials, symbol=None):
    params = (
        {"symbol": symbol}
        if symbol else {}
    )

    rows = _signed_request(
        credentials, "GET",
        OPEN_ORDERS_PATH, params
    )

    if not isinstance(rows, list):
        raise ValueError(
            "ASTER_INVALID_ORDERS_RESPONSE"
        )

    return rows


def _get_position_mode(credentials):
    payload = _signed_request(
        credentials, "GET", POSITION_MODE_PATH
    )

    value = payload.get("dualSidePosition")

    if value is True or value == "true":
        return "hedge"

    if value is False or value == "false":
        return "one_way"

    raise ValueError(
        "ASTER_UNKNOWN_POSITION_MODE"
    )


def _handle_balance(account):
    operation = "balance"

    credentials = _lookup_credentials(account)

    if credentials is None:
        return make_failure(
            operation, name, account,
            "MISSING_CREDENTIALS",
            "Aster credentials are not configured.",
        )

    payload = _signed_request(
        credentials, "GET", ACCOUNT_PATH
    )

    if not isinstance(payload, dict):
        raise ValueError(
            "ASTER_INVALID_ACCOUNT_RESPONSE"
        )

    # These account-level fields are documented as
    # USDT margin totals.
    equity = _decimal(
        payload["totalMarginBalance"]
    )

    withdrawable = _decimal(
        payload["maxWithdrawAmount"]
    )

    margin_used = _decimal(
        payload["totalInitialMargin"]
    )

    position_value = sum(
        (
            abs(_decimal(row["notional"]))
            for row in payload["positions"]
            if str(row["symbol"]).endswith("USDT")
        ),
        Decimal("0"),
    )

    balance = normalize_balance(
        equity, "USDT"
    )

    summary = CanonicalPortfolioSummary(
        account_value=balance.value,
        withdrawable=normalize_balance(
            withdrawable, "USDT"
        ).value,
        margin_used=normalize_balance(
            margin_used, "USDT"
        ).value,
        total_position_value=normalize_balance(
            position_value, "USDT"
        ).value,
        unit="USDT",
    )

    return make_success(
        operation, name, account,
        balance=balance,
        portfolio_summary=summary,
    )




def _truth(value):
    return value is True or str(value).lower() == "true"


def _market_map():
    return {
        str(row["symbol"]): row
        for row in _symbol_rows()
        if row.get("symbol")
    }


def _display_symbol(native, markets):
    return str(
        markets.get(native, {}).get("baseAsset")
        or native
    )


def _position_direction(row):
    position_side = str(
        row.get("positionSide") or "BOTH"
    ).upper()

    if position_side in {"LONG", "SHORT"}:
        return position_side.lower()

    return (
        "long"
        if _decimal(row["positionAmt"]) > 0
        else "short"
    )


def _normalize_positions(rows, markets):
    positions = []

    for row in rows:
        size = abs(
            _decimal(row["positionAmt"])
        )

        if size == 0:
            continue

        native = str(row["symbol"])
        market = markets.get(native, {})

        pnl = _decimal(row["unRealizedProfit"])

        margin_asset = str(
            market.get("marginAsset") or ""
        ).upper()

        # Nominal USD equivalent for known USD-denominated
        # settlement units. Unknown units remain unconfirmed.
        pnl_usd = (
            _format_decimal(pnl)
            if margin_asset in {"USDT", "USDC", "USD"}
            else None
        )

        mark = row.get("markPrice")

        positions.append(
            CanonicalPosition(
                symbol=_display_symbol(native, markets),
                side=_position_direction(row),
                size=_format_decimal(size),
                entry_price=_format_decimal(
                    row["entryPrice"]
                ),
                pnl=_format_decimal(pnl),
                pnl_usd=pnl_usd,
                exchange_instrument=native,
                mark=(
                    _format_decimal(mark)
                    if mark is not None
                    else None
                ),
            )
        )

    return positions


def _is_reducing_order(row):
    if (
        _truth(row.get("reduceOnly"))
        or _truth(row.get("closePosition"))
    ):
        return True

    position_side = str(
        row.get("positionSide") or ""
    ).upper()

    side = str(row.get("side") or "").upper()

    return (
        (position_side == "LONG" and side == "SELL")
        or
        (position_side == "SHORT" and side == "BUY")
    )


def _order_classification(row):
    kind = str(
        row.get("origType")
        or row.get("type")
        or ""
    ).upper()

    reducing = _is_reducing_order(row)

    if kind in {"TAKE_PROFIT", "TAKE_PROFIT_MARKET"}:
        return (
            "take_profit" if reducing else "trigger"
        )

    if kind in {"STOP", "STOP_MARKET"}:
        return (
            "stop_loss" if reducing else "trigger"
        )

    if kind == "TRAILING_STOP_MARKET":
        return "trigger"

    if kind == "LIMIT" and not reducing:
        return "entry_limit"

    return "other"


def _normalize_order_groups(rows, markets):
    groups = defaultdict(list)

    for row in rows:
        native = str(row["symbol"])

        kind = str(
            row.get("origType")
            or row.get("type")
            or "UNKNOWN"
        ).upper()

        side = str(row["side"]).lower()

        classification = _order_classification(row)

        reducing = _is_reducing_order(row)

        position_side = str(
            row.get("positionSide") or "BOTH"
        ).upper()

        groups[
            (
                native,
                side,
                kind,
                classification,
                reducing,
                position_side,
            )
        ].append(row)

    result = []

    for key, items in groups.items():
        (
            native,
            side,
            kind,
            classification,
            reducing,
            position_side,
        ) = key

        quantities = []
        prices = []

        for row in items:
            quantity = max(
                Decimal("0"),
                _decimal(row.get("origQty") or "0")
                - _decimal(
                    row.get("executedQty") or "0"
                ),
            )

            price = _decimal(
                row.get("price") or "0"
            )

            stop = _decimal(
                row.get("stopPrice") or "0"
            )

            if classification in {
                "trigger", "take_profit", "stop_loss"
            } and stop > 0:
                price = stop

            quantities.append(quantity)
            prices.append(price)

        total = sum(
            quantities, Decimal("0")
        )

        vwap = (
            sum(
                (
                    price * quantity
                    for price, quantity in zip(
                        prices, quantities
                    )
                ),
                Decimal("0"),
            ) / total
            if total > 0
            else Decimal("0")
        )

        result.append(
            CanonicalOrderGroup(
                symbol=_display_symbol(
                    native, markets
                ),
                exchange_instrument=native,
                side=side,
                order_count=len(items),
                total_size=_format_decimal(total),
                vwap=_format_decimal(vwap),
                min_price=_format_decimal(min(prices)),
                max_price=_format_decimal(max(prices)),
                classification=classification,
                display_type=kind,
                reduce_only=reducing,
                order_ids=[
                    str(row["orderId"])
                    for row in items
                ],
            )
        )

    return sorted(
        result,
        key=lambda row: (
            row.symbol,
            row.side,
            row.classification,
        ),
    )


def _overlay_protections(positions, orders):
    result = []

    for position in positions:
        tp_prices = []
        sl_prices = []

        closing_side = (
            "SELL"
            if position.side == "long"
            else "BUY"
        )

        for row in orders:
            if (
                str(row.get("symbol"))
                != position.exchange_instrument
            ):
                continue

            if (
                str(row.get("side")).upper()
                != closing_side
            ):
                continue

            hedge_side = str(
                row.get("positionSide") or "BOTH"
            ).upper()

            if hedge_side not in {
                "BOTH", position.side.upper()
            }:
                continue

            classification = (
                _order_classification(row)
            )

            trigger = _decimal(
                row.get("stopPrice") or "0"
            )

            if trigger <= 0:
                continue

            if classification == "take_profit":
                tp_prices.append(trigger)

            if classification == "stop_loss":
                sl_prices.append(trigger)

        result.append(
            replace(
                position,
                tp=(
                    _format_decimal(tp_prices[0])
                    if len(tp_prices) == 1
                    else None
                ),
                sl=(
                    _format_decimal(sl_prices[0])
                    if len(sl_prices) == 1
                    else None
                ),
                tp_count=len(tp_prices),
                sl_count=len(sl_prices),
            )
        )

    return result


def _require_credentials(account):
    credentials = _lookup_credentials(account)

    if credentials is None:
        raise ValueError("MISSING_CREDENTIALS")

    return credentials


def _handle_positions(
    account, operation, include_orders
):
    credentials = _require_credentials(account)
    markets = _market_map()

    # Independent requests use separate thread-local HTTP
    # sessions and share the monotonic nonce generator.
    with ThreadPoolExecutor(max_workers=2) as pool:
        pos_future = pool.submit(
            _fetch_positions, credentials
        )

        order_future = pool.submit(
            _fetch_open_orders, credentials
        )

        position_rows = pos_future.result()
        order_rows = order_future.result()

    positions = _normalize_positions(
        position_rows, markets
    )

    positions = _overlay_protections(
        positions, order_rows
    )

    if not include_orders:
        return make_success(
            operation,
            name,
            account,
            positions=positions,
        )

    return make_success(
        operation,
        name,
        account,
        positions=positions,
        open_order_count=len(order_rows),
        order_groups=_normalize_order_groups(
            order_rows, markets
        ),
    )


def _canonical_instrument(row, requested):
    native = str(row["symbol"])
    base = str(row["baseAsset"])
    quote = str(row["quoteAsset"])

    filters = _filter_map(row)

    price = filters["PRICE_FILTER"]
    lot = filters["LOT_SIZE"]
    minimum = filters["MIN_NOTIONAL"]

    return CanonicalInstrument(
        requested_symbol=str(requested),
        symbol=base,
        display_name=f"{base}/{quote}",
        native_symbol=native,
        display_symbol=base,
        base=base,
        quote=quote,
        market_type="perp",
        price_increment=_format_decimal(
            price["tickSize"]
        ),
        size_increment=_format_decimal(
            lot["stepSize"]
        ),
        minimum_size=_format_decimal(
            lot["minQty"]
        ),
        minimum_notional=_format_decimal(
            minimum["notional"]
        ),
    )


def _handle_list_instruments(account, request):
    _require_credentials(account)

    query = str(
        request.get("query")
        or request.get("symbol")
        or ""
    ).strip().upper()

    instruments = []

    for row in _symbol_rows():
        if (
            row.get("status") != "TRADING"
            or row.get("contractType") != "PERPETUAL"
        ):
            continue

        native = str(row.get("symbol") or "")
        base = str(row.get("baseAsset") or "")

        if query and (
            query not in native.upper()
            and query not in base.upper()
        ):
            continue

        try:
            instrument = _canonical_instrument(
                row, native
            )

            instruments.append(
                instrument.to_dict()
            )

        except (KeyError, ValueError):
            # Do not advertise missing trading constraints.
            continue

    return make_success(
        "list_instruments",
        name,
        account,
        data={
            "instruments": sorted(
                instruments,
                key=lambda row: row["native_symbol"],
            )
        },
    )


def _handle_resolve_instrument(account, request):
    _require_credentials(account)

    requested = (
        request.get("symbol")
        or request.get("requested_symbol")
    )

    row = _find_symbol_row(requested)

    return make_success(
        "resolve_instrument",
        name,
        account,
        instrument=_canonical_instrument(
            row, requested
        ),
    )


def _mark_price(native):
    payload = _public_get(
        MARK_PRICE_PATH,
        {"symbol": native},
    )

    if not isinstance(payload, dict):
        raise ValueError(
            "ASTER_INVALID_MARK_PRICE"
        )

    mark = _decimal(payload["markPrice"])

    if mark <= 0:
        raise ValueError(
            "ASTER_INVALID_MARK_PRICE"
        )

    return mark, payload


def _handle_market_price(account, request):
    _require_credentials(account)

    requested = (
        request.get("symbol")
        or request.get("requested_symbol")
    )

    row = _find_symbol_row(requested)

    instrument = _canonical_instrument(
        row, requested
    )

    native = instrument.native_symbol

    mark, payload = _mark_price(native)

    ticker = _public_get(
        "/fapi/v3/ticker/price",
        {"symbol": native},
    )

    price = _decimal(ticker["price"])

    fields = instrument.to_dict()

    fields["market"] = native

    fields["mark_price"] = (
        _format_decimal(mark)
    )

    fields["price"] = (
        _format_decimal(price)
    )

    if payload.get("indexPrice") is not None:
        fields["oracle_price"] = (
            _format_decimal(payload["indexPrice"])
        )

    if payload.get("lastFundingRate") is not None:
        fields["funding_rate"] = (
            _format_decimal(payload["lastFundingRate"])
        )

    return make_success(
        "market_price",
        name,
        account,
        market_price=CanonicalMarketPrice(
            **fields
        ),
    )


def _preflight_ladder(credentials, children):
    """Enforce venue limits not covered by ladder allocation.

    This does NOT recalculate, resize or reprice any child.
    """
    if not children:
        raise ValueError("ASTER_EMPTY_LADDER")

    native = children[0]["symbol"]
    row = _find_symbol_row(native)

    filters = _filter_map(row)

    maximum = int(
        filters["MAX_NUM_ORDERS"]["limit"]
    )

    open_orders = _fetch_open_orders(
        credentials, native
    )

    if len(open_orders) + len(children) > maximum:
        raise ValueError(
            "ASTER_MAX_OPEN_ORDERS"
        )

    price_filter = filters["PRICE_FILTER"]

    minimum_price = _decimal(
        price_filter["minPrice"]
    )

    maximum_price = _decimal(
        price_filter["maxPrice"]
    )

    percent = filters.get("PERCENT_PRICE")

    mark = None

    if percent:
        mark, _ = _mark_price(native)

    for child in children:
        price = _decimal(child["price"])

        if minimum_price and price < minimum_price:
            raise ValueError(
                "ASTER_PRICE_BELOW_EXCHANGE_MINIMUM"
            )

        if maximum_price and price > maximum_price:
            raise ValueError(
                "ASTER_PRICE_ABOVE_EXCHANGE_MAXIMUM"
            )

        if percent and mark is not None:
            if child["side"] == "BUY":
                maximum_buy = mark * _decimal(
                    percent["multiplierUp"]
                )

                if price > maximum_buy:
                    raise ValueError(
                        "ASTER_BUY_PRICE_FILTER"
                    )

            if child["side"] == "SELL":
                minimum_sell = mark * _decimal(
                    percent["multiplierDown"]
                )

                if price < minimum_sell:
                    raise ValueError(
                        "ASTER_SELL_PRICE_FILTER"
                    )


def _query_by_client_id(credentials, child):
    return _signed_request(
        credentials,
        "GET",
        ORDER_PATH,
        {
            "symbol": child["symbol"],
            "origClientOrderId":
                child["newClientOrderId"],
        },
    )


def _verified_child_report(child, row):
    """Require exact order identity and wire parameters."""

    if not isinstance(row, dict):
        return None

    try:
        if (
            row.get("clientOrderId")
            != child["newClientOrderId"]
        ):
            return None

        if row.get("symbol") != child["symbol"]:
            return None

        if row.get("side") != child["side"]:
            return None

        if row.get("positionSide", "BOTH") != (
            child["positionSide"]
        ):
            return None

        if _decimal(row["origQty"]) != (
            _decimal(child["quantity"])
        ):
            return None

        if _decimal(row["price"]) != (
            _decimal(child["price"])
        ):
            return None

        order_id = row.get("orderId")

        if order_id is None:
            return None

        states = {
            "NEW": "accepted",
            "PARTIALLY_FILLED": "partially_filled",
            "FILLED": "filled",
        }

        status = states.get(row.get("status"))

        if status is None:
            return None

        return {
            "client_order_id":
                child["newClientOrderId"],
            "order_id": str(order_id),
            "status": status,
        }

    except (KeyError, ValueError, ArithmeticError):
        return None


_ACCEPTED_STATES = {
    "accepted", "partially_filled", "filled"
}

# Known definitive order rejection responses.
# Unknown or ambiguous errors are reconciled conservatively.
_DEFINITIVE_REJECTIONS = {
    -1013,
    -1121,
    -2010,
    -2019,
    -2022,
    -2021,
    -4164,
}


def _emit_batch_progress(callback, placed, total):
    from ..ladder_progress import emit_progress

    try:
        emit_progress(
            callback,
            status="submitting",
            placed=placed,
            total=total,
        )
    except Exception:
        # Reporting must never cause a duplicate submission.
        pass


def _run_native_batches(
    credentials,
    children,
    on_progress=None,
    pause_seconds=0.5,
    checkpoint=None,
):
    """Submit each five-order native batch at most once."""

    reports = []
    accepted_ids = set()
    batch_count = 0

    client_ids = [
        child.get("newClientOrderId")
        for child in children
    ]

    if (
        not all(client_ids)
        or len(set(client_ids)) != len(client_ids)
    ):
        raise ValueError(
            "ASTER_DUPLICATE_CLIENT_IDS"
        )

    _emit_batch_progress(
        on_progress, 0, len(children)
    )

    for chunk in _batch_chunks(children):
        batch_count += 1

        raw = None
        rate_limited = False

        try:
            raw = _place_native_batch(
                credentials, chunk
            )

        except AsterAPIError as exc:
            rate_limited = exc.http_status in {
                403, 418, 429
            }

        except Exception:
            # Unknown transport outcome. Never replay.
            pass

        rows = raw if isinstance(raw, list) else []

        by_client = defaultdict(list)

        for row in rows:
            if isinstance(row, dict):
                cid = row.get("clientOrderId")

                if cid:
                    by_client[cid].append(row)

        batch_reports = []

        for index, child in enumerate(chunk):
            cid = child["newClientOrderId"]

            report = None

            matched = by_client.get(cid, [])

            if len(matched) == 1:
                report = _verified_child_report(
                    child, matched[0]
                )

            if report is None and len(rows) == len(chunk):
                indexed = rows[index]

                if (
                    isinstance(indexed, dict)
                    and indexed.get("code")
                    in _DEFINITIVE_REJECTIONS
                ):
                    report = {
                        "client_order_id": cid,
                        "status": "rejected",
                        "error_code": indexed["code"],
                    }

            # ACK-only or ambiguous response:
            # reconcile through read-only order lookup.
            # Do not send further requests on rate-limiting.
            if report is None and not rate_limited:
                try:
                    state = _query_by_client_id(
                        credentials, child
                    )

                    report = _verified_child_report(
                        child, state
                    )

                except AsterAPIError as exc:
                    if exc.http_status in {403, 418, 429}:
                        rate_limited = True

                except Exception:
                    pass

            if report is None:
                report = {
                    "client_order_id": cid,
                    "status": "unknown",
                    "error": (
                        "rate_limited"
                        if rate_limited
                        else "unconfirmed_order_status"
                    ),
                }

            if report["status"] in _ACCEPTED_STATES:
                order_id = report["order_id"]

                if order_id in accepted_ids:
                    report = {
                        "client_order_id": cid,
                        "status": "unknown",
                        "error": "duplicate_exchange_order_id",
                    }

                else:
                    accepted_ids.add(order_id)

            batch_reports.append(report)

        reports.extend(batch_reports)

        if checkpoint is not None:
            checkpoint(reports, batch_count)

        _emit_batch_progress(
            on_progress,
            len(accepted_ids),
            len(children),
        )

        # Fail closed. Do not send more children following
        # a partial or uncertain native batch.
        if rate_limited or any(
            report["status"] not in _ACCEPTED_STATES
            for report in batch_reports
        ):
            break

        if len(reports) < len(children):
            time.sleep(pause_seconds)

    for child in children[len(reports):]:
        reports.append({
            "client_order_id":
                child["newClientOrderId"],
            "status": "unsubmitted",
        })

    return reports, batch_count


def _ladder_execution_result(
    request, children, reports, batch_count
):
    accepted = []
    accepted_volume = Decimal("0")

    for child, report in zip(children, reports):
        if report["status"] in _ACCEPTED_STATES:
            accepted.append(report)

            accepted_volume += _decimal(
                child["quantity"]
            )

    rejected = sum(
        r["status"] == "rejected"
        for r in reports
    )

    unknown = sum(
        r["status"] == "unknown"
        for r in reports
    )

    unsubmitted = sum(
        r["status"] == "unsubmitted"
        for r in reports
    )

    verified = (
        len(accepted) == len(children)
        and not unknown
        and not rejected
        and not unsubmitted
    )

    status = (
        "success" if verified
        else "unknown" if unknown
        else "partial" if accepted
        else "failed"
    )

    return CanonicalLadderResult(
        symbol=str(request["symbol"]),
        side=str(request["side"]),
        distribution=str(
            request["distribution"]
        ),
        requested_order_count=len(children),
        submitted_order_count=len(accepted),
        requested_volume=_format_decimal(
            request["total_volume"]
        ),
        submitted_volume=_format_decimal(
            accepted_volume
        ),
        batch_count=batch_count,
        verified=verified,
        partial=(
            not verified
            and (bool(accepted) or bool(unknown))
        ),
        status=status,
        accepted_child_count=len(accepted),
        rejected_child_count=rejected,
        uncertain_child_count=unknown,
        not_attempted_child_count=unsubmitted,
        child_order_ids=[
            item["order_id"]
            for item in accepted
        ],
        batches=reports,
        rate_limited=any(
            item.get("error") == "rate_limited"
            for item in reports
        ),
    )


def _handle_ladder_dry_run(account, request):
    credentials = _require_credentials(account)

    position_mode = _get_position_mode(credentials)

    children = _confirmed_children(
        request, position_mode
    )

    _preflight_confirmed_ladder(
        credentials,
        children,
        request["confirmed_plan"]["instrument"],
    )

    result = CanonicalLadderResult(
        symbol=str(request["symbol"]),
        side=str(request["side"]),
        distribution=str(request["distribution"]),
        requested_order_count=len(children),
        submitted_order_count=0,
        requested_volume=_format_decimal(
            request["total_volume"]
        ),
        submitted_volume="0",
        batch_count=0,
        verified=False,
        status="dry_run",
        accepted_child_count=0,
        not_attempted_child_count=len(children),
    )

    return make_success(
        "ladder",
        name,
        account,
        ladder=result,
        data={
            "dry_run": True,
            "execution": "batch",
            "native_batch_size": NATIVE_BATCH_SIZE,
            "planned_batches": (
                len(children) + NATIVE_BATCH_SIZE - 1
            ) // NATIVE_BATCH_SIZE,
            "children": children,
        },
    )


def execute(request: Mapping[str, Any]):
    operation = str(
        request.get("operation") or ""
    ).strip().lower()

    account = str(
        request.get("account") or ""
    ).strip().lower()

    try:
        if operation == "balance":
            return _handle_balance(account)

        if operation == "positions_orders":
            return _handle_positions(
                account, operation, True
            )

        if operation == "positions_management":
            return _handle_positions(
                account, operation, False
            )

        if operation == "list_instruments":
            return _handle_list_instruments(
                account, request
            )

        if operation == "resolve_instrument":
            return _handle_resolve_instrument(
                account, request
            )

        if operation == "market_price":
            return _handle_market_price(
                account, request
            )

        if operation == "plan_ladder":
            return make_success(
                operation, name, account,
                data={"plan": _plan_ladder(request)},
            )

        if operation == "ladder":
            if request.get("dry_run") is True:
                return _handle_ladder_dry_run(
                    account, request
                )

            _assert_writes_enabled()

            return _handle_ladder_live(
                account, request
            )

        if operation in {
            "new_order",
            "market_order",
            "cancel_orders",
            "cancel_order_group",
            "close_position",
            "set_tp",
            "set_sl",
        }:
            if _truth(request.get("dry_run")):
                raise RuntimeError(
                    "ASTER_DRY_RUN_NO_WRITES"
                )

            _assert_writes_enabled()

            if operation in {"new_order", "market_order"}:
                return _handle_new_order(
                    account, request
                )

            if operation in {
                "cancel_orders",
                "cancel_order_group",
            }:
                return _handle_cancel_order_group(
                    account, request
                )

            if operation == "close_position":
                return _handle_close_position(
                    account, request
                )

            return _handle_set_protection(
                account, request, operation
            )

        return make_failure(
            operation or "unknown",
            name, account,
            "NOT_IMPLEMENTED",
            "Aster operation is not enabled yet.",
        )

    except AsterAPIError as exc:
        return make_failure(
            operation, name, account,
            "ASTER_API_ERROR",
            str(exc),
        )

    except Exception as exc:
        message = str(exc)

        safe_message = (
            message
            if message.startswith(
                (
                    "ASTER_",
                    "INVALID_",
                    "CONFIRMED_",
                    "MISSING_",
                )
            )
            and len(message) < 160
            else type(exc).__name__
        )

        return make_failure(
            operation, name, account,
            "ASTER_REQUEST_ERROR",
            safe_message,
        )


def _writes_enabled():
    """Require two explicit installation-local flags.

    Never obtain write permission from inherited
    environment variables or a frontend request.
    """
    values = _combined_aster_env()

    enabled = str(
        values.get(
            "ASTER_WRITE_ENABLED", ("", "", "")
        )[1]
    ).strip()

    dry_run = str(
        values.get(
            "ASTER_DRY_RUN", ("", "1", "")
        )[1]
    ).strip()

    return enabled == "1" and dry_run == "0"


def _assert_writes_enabled():
    if not _writes_enabled():
        raise RuntimeError(
            "ASTER_WRITES_DISABLED"
        )


def _account_tag(credentials):
    # Scope locks to the underlying Aster account, not
    # just its LocalDex alias.
    return hashlib.sha256(
        credentials["user"].lower().encode()
    ).hexdigest()[:32]


def _interval_seconds(rule):
    units = {
        "SECOND": 1,
        "MINUTE": 60,
        "HOUR": 3600,
        "DAY": 86400,
    }

    return (
        units[str(rule["interval"]).upper()]
        * int(rule["intervalNum"])
    )


def _rate_gap_seconds(
    rules, order_count, request_weight
):
    """Use 80% of venue-reported capacity."""
    order_gap = 0.0
    weight_gap = 0.0

    found_order_limit = False

    for rule in rules:
        kind = str(rule["rateLimitType"]).upper()

        if kind not in {"ORDERS", "REQUEST_WEIGHT"}:
            continue

        limit = int(rule["limit"])

        if limit <= 0:
            raise RuntimeError(
                "ASTER_INVALID_RATE_LIMIT"
            )

        interval = _interval_seconds(rule)

        if kind == "ORDERS":
            found_order_limit = True

            order_gap = max(
                order_gap,
                order_count
                * interval
                / (limit * 0.8),
            )

        else:
            weight_gap = max(
                weight_gap,
                request_weight
                * interval
                / (limit * 0.8),
            )

    if order_count and not found_order_limit:
        raise RuntimeError(
            "ASTER_ORDER_RATE_LIMIT_UNAVAILABLE"
        )

    return order_gap, weight_gap


def _check_rate_cooldown():
    with _rate_lock:
        if time.monotonic() < _rate_blocked_until:
            raise AsterAPIError(
                http_status=429
            )


def _observe_rate_headers(response):
    global _rate_blocked_until

    cooldown = 0.0

    if response.status_code in {403, 418, 429}:
        cooldown = 60.0

        try:
            cooldown = max(
                cooldown,
                float(
                    response.headers.get(
                        "Retry-After", "0"
                    )
                ),
            )

        except (ValueError, TypeError):
            pass

    letters = {
        "SECOND": "S",
        "MINUTE": "M",
        "HOUR": "H",
        "DAY": "D",
    }

    for rule in _metadata_rate_limits:
        try:
            kind = str(
                rule["rateLimitType"]
            ).upper()

            if kind == "ORDERS":
                prefix = "X-MBX-ORDER-COUNT-"

            elif kind == "REQUEST_WEIGHT":
                prefix = "X-MBX-USED-WEIGHT-"

            else:
                continue

            suffix = (
                str(rule["intervalNum"])
                + letters[rule["interval"]]
            )

            used = response.headers.get(
                prefix + suffix
            )

            if used is not None and (
                int(used) >= int(rule["limit"]) * 0.9
            ):
                cooldown = max(
                    cooldown,
                    _interval_seconds(rule),
                )

        except (KeyError, ValueError, TypeError):
            continue

    if cooldown:
        with _rate_lock:
            _rate_blocked_until = max(
                _rate_blocked_until,
                time.monotonic() + cooldown,
            )


def _pace_write(credentials, method, path, params):
    # Refresh the cached rules from actual exchangeInfo.
    _symbol_rows()

    if not _metadata_rate_limits:
        raise RuntimeError(
            "ASTER_RATE_LIMIT_METADATA_UNAVAILABLE"
        )

    if method == "POST" and path == BATCH_ORDER_PATH:
        order_count = len(
            json.loads(params["batchOrders"])
        )

        weight = 5

    elif method == "POST" and path == ORDER_PATH:
        order_count = 1
        weight = 1

    else:
        order_count = 0
        weight = 1

    order_gap, weight_gap = _rate_gap_seconds(
        _metadata_rate_limits,
        order_count,
        weight,
    )

    account_key = _account_tag(credentials)

    with _rate_lock:
        now = time.monotonic()

        if now < _rate_blocked_until:
            raise AsterAPIError(
                http_status=429
            )

        scheduled = max(
            now,
            _rate_next.get("ip", now),
            _rate_next.get(account_key, now),
        )

        _rate_next["ip"] = scheduled + weight_gap

        _rate_next[account_key] = (
            scheduled + order_gap
        )

    delay = scheduled - time.monotonic()

    if delay > 0:
        time.sleep(delay)

    _check_rate_cooldown()


def _journal_root():
    return private_directory(
        journal_dir("aster")
    )


def _sync_directory(path):
    fd = os.open(
        str(path),
        os.O_RDONLY | os.O_DIRECTORY,
    )

    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _account_write_lock(credentials):
    root = _journal_root()

    lock_path = root / (
        _account_tag(credentials) + ".lock"
    )

    fd = os.open(
        str(lock_path),
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
        0o600,
    )

    try:
        try:
            fcntl.flock(
                fd,
                fcntl.LOCK_EX | fcntl.LOCK_NB,
            )

        except BlockingIOError:
            raise RuntimeError(
                "ASTER_ACCOUNT_WRITE_IN_PROGRESS"
            ) from None

        yield

    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _write_json_file(path, record):
    fd = os.open(
        str(path),
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | os.O_NOFOLLOW,
        0o600,
    )

    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(
            record,
            file,
            sort_keys=True,
            separators=(",", ":"),
        )

        file.flush()
        os.fsync(file.fileno())


def _journal_save(path, record):
    temp = path.with_name(
        "." + uuid.uuid4().hex + ".tmp"
    )

    _write_json_file(temp, record)

    os.replace(temp, path)

    _sync_directory(path.parent)


def _check_unresolved_journals(credentials):
    root = _journal_root()
    tag = _account_tag(credentials)

    for path in root.glob(tag + "-*.json"):
        try:
            record = json.loads(
                path.read_text(encoding="utf-8")
            )

        except Exception:
            raise RuntimeError(
                "ASTER_JOURNAL_RECONCILIATION_REQUIRED"
            ) from None

        if record.get("state") != "resolved":
            raise RuntimeError(
                "ASTER_PREVIOUS_WRITE_UNRESOLVED"
            )


def _journal_begin(
    credentials, operation, execution_key, payload
):
    root = _journal_root()
    tag = _account_tag(credentials)

    digest = hashlib.sha256(
        str(execution_key).encode()
    ).hexdigest()

    path = root / (
        tag + "-" + digest + ".json"
    )

    # An identical confirmation may not be replayed.
    if path.exists():
        raise RuntimeError(
            "ASTER_CONFIRMATION_ALREADY_EXECUTED"
        )

    # Do not place new exposure while a previous
    # ambiguous request has not been reconciled.
    if operation != "cancel":
        _check_unresolved_journals(credentials)

    record = {
        "exchange": "aster",
        "account": credentials["account"],
        "operation": operation,
        "execution_key": digest,
        "state": "pending",
        "created_at": int(time.time()),
        "payload": payload,
        "reports": [],
    }

    try:
        _write_json_file(path, record)

    except FileExistsError:
        raise RuntimeError(
            "ASTER_CONFIRMATION_ALREADY_EXECUTED"
        ) from None

    _sync_directory(root)

    return path, record


def _journal_finish(path, record, state, result):
    record["state"] = state
    record["result"] = result
    record["updated_at"] = int(time.time())

    _journal_save(path, record)


def _handle_ladder_live(account, request):
    _assert_writes_enabled()

    credentials = _require_credentials(account)

    # Only the native batch route is used.
    # No sequential individual-order fallback.
    with _account_write_lock(credentials):
        _check_unresolved_journals(credentials)

        position_mode = _get_position_mode(
            credentials
        )

        children = _confirmed_children(
            request, position_mode
        )

        _preflight_confirmed_ladder(
            credentials,
            children,
            request["confirmed_plan"]["instrument"],
        )

        plan = request.get("confirmed_plan") or {}

        digest = str(
            plan.get("_confirmation_digest") or ""
        )

        if not re.fullmatch(
            r"[0-9a-f]{64}", digest
        ):
            raise ValueError(
                "ASTER_CONFIRMATION_DIGEST_REQUIRED"
            )

        # Every client order ID is saved before the
        # first native batch touches the exchange.
        journal_path, record = _journal_begin(
            credentials,
            "ladder",
            digest,
            {
                "symbol": children[0]["symbol"],
                "children": children,
                "confirmation_digest": digest,
            },
        )

        def checkpoint(reports, batch_count):
            record["reports"] = list(reports)

            record["batch_count"] = batch_count

            record["updated_at"] = int(
                time.time()
            )

            _journal_save(
                journal_path, record
            )

        reports, batches = _run_native_batches(
            credentials,
            children,
            on_progress=request.get("on_progress"),
            # Transport now performs dynamic pacing.
            pause_seconds=0,
            checkpoint=checkpoint,
        )

        result = _ladder_execution_result(
            request,
            children,
            reports,
            batches,
        )

        record["reports"] = reports

        unresolved = bool(
            result.uncertain_child_count
        )

        _journal_finish(
            journal_path,
            record,
            (
                "unresolved"
                if unresolved
                else "resolved"
            ),
            result.to_dict(),
        )

        data = {
            "execution": "batch",
            "native_batch_size": NATIVE_BATCH_SIZE,
            "journal_id": journal_path.stem,
            "requested": len(children),
            "accepted": result.accepted_child_count,
            "rejected": result.rejected_child_count,
            "unknown": result.uncertain_child_count,
            "unsubmitted":
                result.not_attempted_child_count,
        }

        if result.verified:
            return make_success(
                "ladder",
                name,
                account,
                ladder=result,
                data=data,
            )

        return make_failure(
            "ladder",
            name,
            account,
            (
                "ASTER_ORDER_STATUS_UNKNOWN"
                if unresolved
                else "ASTER_LADDER_INCOMPLETE"
            ),
            (
                "Aster ladder incomplete. "
                "Review the reported child outcomes. "
                "Do not blindly retry."
            ),
            ladder=result,
            data=data,
        )


def _positive(value, field):
    result = _decimal(value)

    if result <= 0:
        raise ValueError(
            "INVALID_ASTER_" + field.upper()
        )

    return result


def _validate_price(row, price):
    rules = _filter_map(row)["PRICE_FILTER"]

    tick = _decimal(rules["tickSize"])
    minimum = _decimal(rules["minPrice"])
    maximum = _decimal(rules["maxPrice"])

    if price <= 0:
        raise ValueError("ASTER_INVALID_PRICE")

    if minimum and price < minimum:
        raise ValueError("ASTER_PRICE_BELOW_MINIMUM")

    if maximum and price > maximum:
        raise ValueError("ASTER_PRICE_ABOVE_MAXIMUM")

    if tick <= 0 or (price - minimum) % tick != 0:
        raise ValueError("ASTER_INVALID_PRICE_INCREMENT")


def _validate_quantity(
    row, quantity, order_type
):
    filters = _filter_map(row)

    key = (
        "MARKET_LOT_SIZE"
        if order_type == "MARKET"
        else "LOT_SIZE"
    )

    rules = filters.get(key)

    if not rules:
        raise ValueError(
            "ASTER_QUANTITY_FILTER_UNAVAILABLE"
        )

    minimum = _decimal(rules["minQty"])
    maximum = _decimal(rules["maxQty"])
    step = _decimal(rules["stepSize"])

    if quantity <= 0 or quantity < minimum:
        raise ValueError(
            "ASTER_QUANTITY_BELOW_MINIMUM"
        )

    if maximum and quantity > maximum:
        raise ValueError(
            "ASTER_QUANTITY_ABOVE_MAXIMUM"
        )

    if step <= 0 or (
        quantity - minimum
    ) % step != 0:
        raise ValueError(
            "ASTER_INVALID_SIZE_INCREMENT"
        )


def _requested_position_side(value):
    side = str(value or "").strip().lower()

    if side in {"long", "buy"}:
        return "long"

    if side in {"short", "sell"}:
        return "short"

    raise ValueError(
        "ASTER_POSITION_SIDE_REQUIRED"
    )


def _target_position(credentials, native, side):
    matches = [
        row for row in _fetch_positions(credentials)
        if str(row["symbol"]) == native
        and _position_direction(row) == side
    ]

    if len(matches) != 1:
        raise ValueError(
            "ASTER_POSITION_NOT_FOUND_OR_AMBIGUOUS"
        )

    return matches[0]


def _position_quantity(row):
    return abs(
        _decimal(row["positionAmt"])
    )


def _build_order_wire(
    row, side, order_type, quantity,
    price, position_mode, reducing=False
):
    side = str(side).upper()
    order_type = str(order_type).upper()

    if side not in {"BUY", "SELL"}:
        raise ValueError("INVALID_SIDE")

    if order_type not in {"MARKET", "LIMIT"}:
        raise ValueError(
            "ASTER_UNSUPPORTED_ORDER_TYPE"
        )

    if position_mode not in {"one_way", "hedge"}:
        raise ValueError(
            "ASTER_UNKNOWN_POSITION_MODE"
        )

    _validate_quantity(
        row, quantity, order_type
    )

    if position_mode == "one_way":
        position_side = "BOTH"

    elif reducing:
        position_side = (
            "LONG" if side == "SELL"
            else "SHORT"
        )

    else:
        position_side = (
            "LONG" if side == "BUY"
            else "SHORT"
        )

    payload = {
        "symbol": str(row["symbol"]),
        "side": side,
        "positionSide": position_side,
        "type": order_type,
        "quantity": _format_decimal(quantity),
        "newClientOrderId":
            "ld-" + uuid.uuid4().hex,
    }

    # Aster explicitly prohibits reduceOnly in hedge mode.
    if reducing and position_mode == "one_way":
        payload["reduceOnly"] = "true"

    if order_type == "LIMIT":
        _validate_price(row, price)

        payload["price"] = _format_decimal(price)
        payload["timeInForce"] = "GTC"

    else:
        payload["newOrderRespType"] = "RESULT"

    return payload


def _validate_entry_notional(
    row, quantity, price
):
    minimum = _decimal(
        _filter_map(row)["MIN_NOTIONAL"]["notional"]
    )

    if quantity * price < minimum:
        raise ValueError(
            "ASTER_ORDER_BELOW_MIN_NOTIONAL"
        )


def _verify_single_order(child, row):
    """Match the actual exchange order to the exact intent."""
    if not isinstance(row, dict):
        return None

    try:
        if row.get("clientOrderId") != (
            child["newClientOrderId"]
        ):
            return None

        for key in ("symbol", "side"):
            if row.get(key) != child[key]:
                return None

        if row.get("positionSide", "BOTH") != (
            child["positionSide"]
        ):
            return None

        kind = str(
            row.get("origType")
            or row.get("type")
            or ""
        )

        if kind != child["type"]:
            return None

        if "quantity" in child:
            if _decimal(row["origQty"]) != (
                _decimal(child["quantity"])
            ):
                return None

        if "price" in child:
            if _decimal(row["price"]) != (
                _decimal(child["price"])
            ):
                return None

        if "stopPrice" in child:
            if _decimal(row["stopPrice"]) != (
                _decimal(child["stopPrice"])
            ):
                return None

        if _truth(child.get("reduceOnly")):
            if not _truth(row.get("reduceOnly")):
                return None

        if _truth(child.get("closePosition")):
            if not _truth(row.get("closePosition")):
                return None

        if row.get("orderId") is None:
            return None

        states = {
            "NEW": "accepted",
            "PARTIALLY_FILLED": "partially_filled",
            "FILLED": "filled",
        }

        return states.get(row.get("status"))

    except (
        KeyError, ValueError, ArithmeticError
    ):
        return None


def _execute_single_order(credentials, child):
    """One POST only, followed by read-only reconciliation."""
    response = None
    blocked = False

    try:
        response = _signed_request(
            credentials,
            "POST",
            ORDER_PATH,
            child,
        )

    except AsterAPIError as exc:
        blocked = exc.http_status in {
            403, 418, 429
        }

        if exc.code in _DEFINITIVE_REJECTIONS:
            return "rejected", None

    except Exception:
        pass

    status = _verify_single_order(
        child, response
    )

    if status:
        return status, response

    if not blocked:
        try:
            response = _query_by_client_id(
                credentials, child
            )

            status = _verify_single_order(
                child, response
            )

            if status:
                return status, response

        except Exception:
            pass

    return "unknown", None


def _write_key(operation, request):
    request_id = str(
        request.get("request_id") or ""
    ).strip()

    return (
        operation + ":" +
        (request_id or uuid.uuid4().hex)
    )


def _single_report(child, status, response):
    return {
        "client_order_id": child["newClientOrderId"],
        "status": status,
        "order_id": (
            str(response["orderId"])
            if response is not None
            else None
        ),
    }


def _handle_new_order(account, request):
    credentials = _require_credentials(account)

    requested = str(
        request.get("symbol") or ""
    )

    side = str(
        request.get("side") or ""
    ).upper()

    kind = str(
        request.get("order_type")
        or request.get("type")
        or (
            "market"
            if request.get("operation") == "market_order"
            else "limit"
        )
    ).upper()

    if kind not in {"LIMIT", "MARKET"}:
        raise ValueError(
            "ASTER_UNSUPPORTED_ORDER_TYPE"
        )

    quantity = _positive(
        request.get("volume")
        or request.get("size")
        or request.get("quantity"),
        "quantity",
    )

    price = (
        _positive(request.get("price"), "price")
        if kind == "LIMIT"
        else None
    )

    reducing = _truth(
        request.get("reduce_only")
        or request.get("reduceOnly")
    )

    with _account_write_lock(credentials):
        _check_unresolved_journals(credentials)

        row = _find_symbol_row(requested)
        native = str(row["symbol"])

        mode = _get_position_mode(credentials)

        if reducing:
            direction = (
                "long" if side == "SELL"
                else "short"
            )

            position = _target_position(
                credentials, native, direction
            )

            if quantity > _position_quantity(position):
                raise ValueError(
                    "ASTER_REDUCE_QUANTITY_EXCEEDS_POSITION"
                )

        child = _build_order_wire(
            row,
            side,
            kind,
            quantity,
            price,
            mode,
            reducing,
        )

        if not reducing:
            reference_price = price

            if reference_price is None:
                reference_price, _ = _mark_price(native)

            _validate_entry_notional(
                row,
                quantity,
                reference_price,
            )

        if kind == "LIMIT":
            _preflight_ladder(
                credentials, [child]
            )

        journal_path, record = _journal_begin(
            credentials,
            "new_order",
            _write_key("new_order", request),
            {"order": child},
        )

        status, response = _execute_single_order(
            credentials, child
        )

        verified = status in _ACCEPTED_STATES

        submitted_price = price or Decimal("0")

        if response and kind == "MARKET":
            submitted_price = _decimal(
                response.get("avgPrice") or "0"
            )

        result = CanonicalOrderResult(
            symbol=requested,
            side=side.lower(),
            order_type=kind.lower(),
            requested_volume=_format_decimal(quantity),
            requested_price=_format_decimal(
                price or Decimal("0")
            ),
            submitted_volume=(
                _format_decimal(quantity)
                if verified else "0"
            ),
            submitted_price=(
                _format_decimal(submitted_price)
                if verified else "0"
            ),
            verified=verified,
            status=status,
            exchange_order_id=(
                str(response["orderId"])
                if response else None
            ),
            client_order_id=child["newClientOrderId"],
        )

        record["reports"] = [
            _single_report(child, status, response)
        ]

        _journal_finish(
            journal_path,
            record,
            (
                "unresolved"
                if status == "unknown"
                else "resolved"
            ),
            result.to_dict(),
        )

        if verified:
            return make_success(
                "new_order",
                name,
                account,
                order=result,
            )

        return make_failure(
            "new_order",
            name,
            account,
            "ASTER_ORDER_NOT_VERIFIED",
            "Order was rejected or remains unconfirmed.",
            order=result,
        )


def _cancel_exact(credentials, native, targets):
    """Cancel only captured IDs, in native batches of ten."""
    ids = list(dict.fromkeys(
        str(int(value)) for value in targets
    ))

    confirmed_cancelled = set()
    absent = set()
    batches = []
    rate_limited = False

    for offset in range(
        0, len(ids), NATIVE_CANCEL_BATCH_SIZE
    ):
        group = ids[
            offset:offset + NATIVE_CANCEL_BATCH_SIZE
        ]

        try:
            response = _cancel_native_batch(
                credentials, native, group
            )

        except AsterAPIError as exc:
            rate_limited = exc.http_status in {
                403, 418, 429
            }

            batches.append({
                "targeted": len(group),
                "confirmed": 0,
            })

            break

        except Exception:
            batches.append({
                "targeted": len(group),
                "confirmed": 0,
            })

            break

        successes = set()

        if isinstance(response, list):
            for row in response:
                if not isinstance(row, dict):
                    continue

                oid = str(
                    row.get("orderId") or ""
                )

                if (
                    oid in group
                    and row.get("symbol") == native
                    and row.get("status") == "CANCELED"
                ):
                    successes.add(oid)

        confirmed_cancelled.update(successes)

        batches.append({
            "targeted": len(group),
            "confirmed": len(successes),
        })

        if len(successes) != len(group):
            # Incomplete response: reconcile before
            # considering any further cancellation.
            break

    absent.update(confirmed_cancelled)

    if ids and not rate_limited:
        try:
            current = _fetch_open_orders(
                credentials, native
            )

            open_ids = {
                str(row["orderId"])
                for row in current
            }

            absent.update(
                set(ids) - open_ids
            )

        except Exception:
            pass

    return {
        "targeted": len(ids),
        "cancelled": len(confirmed_cancelled),
        "absent": len(absent),
        "remaining": len(ids) - len(absent),
        "batches": batches,
        "rate_limited": rate_limited,
        "verified": len(absent) == len(ids),
    }


def _cancel_scope_matches(
    row, side, order_type
):
    if side != "all" and (
        str(row.get("side") or "").lower() != side
    ):
        return False

    kind = str(
        row.get("origType")
        or row.get("type")
        or ""
    ).lower()

    classification = _order_classification(row)

    if order_type == "all":
        return True

    if order_type in {"tp", "take_profit"}:
        return classification == "take_profit"

    if order_type in {"sl", "stop_loss"}:
        return classification == "stop_loss"

    if order_type == "entry_limit":
        return classification == "entry_limit"

    if order_type in {"trigger", "other"}:
        return classification == order_type

    return kind == order_type


def _handle_cancel_order_group(account, request):
    credentials = _require_credentials(account)

    requested = str(
        request.get("symbol") or ""
    )

    side = str(
        request.get("side") or ""
    ).lower()

    kind = str(
        request.get("order_type") or ""
    ).lower()

    if not requested or side not in {
        "buy", "sell", "all"
    } or not kind:
        raise ValueError(
            "ASTER_EXACT_CANCEL_SCOPE_REQUIRED"
        )

    with _account_write_lock(credentials):
        row = _find_symbol_row(requested)
        native = row["symbol"]

        orders = _fetch_open_orders(
            credentials, native
        )

        matches = [
            order for order in orders
            if order["symbol"] == native
            and _cancel_scope_matches(
                order, side, kind
            )
        ]

        selected_ids = request.get("order_ids")

        if selected_ids is not None:
            if not isinstance(
                selected_ids, (list, tuple)
            ):
                raise ValueError(
                    "ASTER_INVALID_CANCEL_ORDER_IDS"
                )

            selected_ids = {
                str(value)
                for value in selected_ids
            }

            matches = [
                order for order in matches
                if str(order["orderId"])
                in selected_ids
            ]

        elif kind == "limit":
            classes = {
                _order_classification(order)
                for order in matches
            }

            if len(classes) > 1:
                raise ValueError(
                    "ASTER_AMBIGUOUS_LIMIT_CANCEL_GROUP"
                )

        ids = [
            str(order["orderId"])
            for order in matches
        ]

        journal_path, record = _journal_begin(
            credentials,
            "cancel",
            _write_key("cancel", request),
            {
                "symbol": native,
                "order_ids": ids,
            },
        )

        summary = _cancel_exact(
            credentials, native, ids
        )

        verified = summary["verified"]

        result = CanonicalCancelGroupResult(
            symbol=requested,
            side=side,
            targeted_order_count=summary["targeted"],
            cancelled_order_count=summary["cancelled"],
            confirmed_absent_count=summary["absent"],
            remaining_target_count=summary["remaining"],
            verified=verified,
            partial=(
                not verified
                and summary["absent"] > 0
            ),
            status=(
                "success" if verified
                else "partial" if summary["absent"]
                else "unknown"
            ),
            batch_count=len(summary["batches"]),
            batches=summary["batches"],
            requested_cancel_count=summary["targeted"],
            verified_cancel_count=summary["absent"],
            rate_limited=summary["rate_limited"],
        )

        _journal_finish(
            journal_path,
            record,
            "resolved" if verified else "unresolved",
            result.to_dict(),
        )

        if verified:
            return make_success(
                "cancel_order_group",
                name,
                account,
                cancel_group=result,
            )

        return make_failure(
            "cancel_order_group",
            name,
            account,
            "ASTER_CANCEL_INCOMPLETE",
            "Some targeted orders were not confirmed absent.",
            cancel_group=result,
        )


def _handle_close_position(account, request):
    credentials = _require_credentials(account)

    requested = str(
        request.get("symbol") or ""
    )

    direction = _requested_position_side(
        request.get("side")
    )

    with _account_write_lock(credentials):
        _check_unresolved_journals(credentials)

        row = _find_symbol_row(requested)
        native = row["symbol"]

        position = _target_position(
            credentials, native, direction
        )

        quantity = _position_quantity(position)

        child = _build_order_wire(
            row,
            "SELL" if direction == "long" else "BUY",
            "MARKET",
            quantity,
            None,
            _get_position_mode(credentials),
            reducing=True,
        )

        journal_path, record = _journal_begin(
            credentials,
            "close_position",
            _write_key("close_position", request),
            {"order": child},
        )

        status, response = _execute_single_order(
            credentials, child
        )

        verified = False
        remaining = None

        if status in _ACCEPTED_STATES:
            try:
                remaining = sum(
                    (
                        _position_quantity(item)
                        for item in _fetch_positions(
                            credentials
                        )
                        if item["symbol"] == native
                        and _position_direction(item)
                        == direction
                    ),
                    Decimal("0"),
                )

                verified = remaining == 0

            except Exception:
                pass

        result = CanonicalPositionActionResult(
            operation="close_position",
            symbol=requested,
            verified=verified,
            status=(
                "success" if verified
                else "rejected" if status == "rejected"
                else "unknown"
            ),
            exchange_order_id=(
                str(response["orderId"])
                if response else None
            ),
            current_side=direction,
            current_size=(
                _format_decimal(remaining)
                if remaining is not None
                else None
            ),
        )

        record["reports"] = [
            _single_report(child, status, response)
        ]

        _journal_finish(
            journal_path,
            record,
            (
                "resolved"
                if verified or status == "rejected"
                else "unresolved"
            ),
            result.to_dict(),
        )

        if verified:
            return make_success(
                "close_position",
                name,
                account,
                position_action=result,
            )

        return make_failure(
            "close_position",
            name,
            account,
            "ASTER_CLOSE_NOT_VERIFIED",
            "The requested position was not confirmed closed.",
            position_action=result,
        )


def _protection_wire(
    row, direction, operation, price, mode, mark
):
    _validate_price(row, price)

    if mode not in {"one_way", "hedge"}:
        raise ValueError(
            "ASTER_UNKNOWN_POSITION_MODE"
        )

    above_mark = (
        (direction == "long" and operation == "set_tp")
        or
        (direction == "short" and operation == "set_sl")
    )

    if above_mark and price <= mark:
        raise ValueError(
            "ASTER_INVALID_PROTECTION_TRIGGER"
        )

    if not above_mark and price >= mark:
        raise ValueError(
            "ASTER_INVALID_PROTECTION_TRIGGER"
        )

    return {
        "symbol": row["symbol"],
        "side": (
            "SELL" if direction == "long"
            else "BUY"
        ),
        "positionSide": (
            "BOTH" if mode == "one_way"
            else direction.upper()
        ),
        "type": (
            "TAKE_PROFIT_MARKET"
            if operation == "set_tp"
            else "STOP_MARKET"
        ),
        "stopPrice": _format_decimal(price),
        "closePosition": "true",
        "workingType": "MARK_PRICE",
        "newClientOrderId":
            "ld-" + uuid.uuid4().hex,
    }


def _same_kind_protections(
    orders, native, direction, operation
):
    classification = (
        "take_profit"
        if operation == "set_tp"
        else "stop_loss"
    )

    closing_side = (
        "SELL" if direction == "long"
        else "BUY"
    )

    return [
        str(order["orderId"])
        for order in orders
        if str(order["symbol"]) == native
        and str(order.get("side")) == closing_side
        and str(
            order.get("positionSide") or "BOTH"
        ) in {"BOTH", direction.upper()}
        and _order_classification(order) == classification
    ]


def _handle_set_protection(
    account, request, operation
):
    credentials = _require_credentials(account)

    requested = str(
        request.get("symbol") or ""
    )

    direction = _requested_position_side(
        request.get("side")
    )

    price = _decimal(request["price"])

    if price < 0:
        raise ValueError(
            "ASTER_INVALID_PROTECTION_PRICE"
        )

    with _account_write_lock(credentials):
        _check_unresolved_journals(credentials)

        row = _find_symbol_row(requested)
        native = row["symbol"]

        _target_position(
            credentials, native, direction
        )

        orders = _fetch_open_orders(
            credentials, native
        )

        old_ids = _same_kind_protections(
            orders, native, direction, operation
        )

        child = None

        if price > 0:
            mark, _ = _mark_price(native)

            child = _protection_wire(
                row,
                direction,
                operation,
                price,
                _get_position_mode(credentials),
                mark,
            )

        journal_path, record = _journal_begin(
            credentials,
            operation,
            _write_key(operation, request),
            {
                "symbol": native,
                "new_order": child,
                "previous_order_ids": old_ids,
            },
        )

        response = None
        status = "accepted"

        if child is not None:
            # Place the replacement before removing
            # existing protection. Preserve existing
            # orders if replacement cannot be verified.
            status, response = _execute_single_order(
                credentials, child
            )

            record["reports"] = [
                _single_report(child, status, response)
            ]

            # Persist acknowledgement before cancellation.
            _journal_save(journal_path, record)

        verified = False

        if child is None or status == "accepted":
            cancellation = _cancel_exact(
                credentials, native, old_ids
            )

            record["previous_order_cancellation"] = (
                cancellation
            )

            verified = cancellation["verified"]

        result = CanonicalPositionActionResult(
            operation=operation,
            symbol=requested,
            verified=verified,
            price=_format_decimal(price),
            removed=(
                verified and price == 0
            ),
            status=(
                "success" if verified
                else "rejected" if status == "rejected"
                else "unknown"
            ),
            exchange_order_id=(
                str(response["orderId"])
                if response else None
            ),
            current_side=direction,
        )

        _journal_finish(
            journal_path,
            record,
            (
                "resolved"
                if verified or status == "rejected"
                else "unresolved"
            ),
            result.to_dict(),
        )

        if verified:
            return make_success(
                operation,
                name,
                account,
                position_action=result,
            )

        return make_failure(
            operation,
            name,
            account,
            "ASTER_PROTECTION_NOT_VERIFIED",
            "Review the position and existing protection.",
            position_action=result,
        )



def finalize_ladder_plan(plan, request):
    """Add confirmation identity, without changing allocation."""
    finalized = dict(plan)

    finalized["_aster_plan_id"] = uuid.uuid4().hex

    return seal_confirmed_futures_plan(
        finalized, request
    )



def _preflight_confirmed_ladder(
    credentials, children, snapshot
):
    """Check current account capacity, not ladder mathematics."""
    if not children:
        raise ValueError("ASTER_EMPTY_LADDER")

    native = str(snapshot["symbol"]).upper()

    if any(
        item["symbol"] != native
        for item in children
    ):
        raise ValueError(
            "ASTER_CONFIRMED_INSTRUMENT_CHANGED"
        )

    maximum = int(snapshot["maximum_orders"])

    if maximum <= 0:
        raise ValueError(
            "ASTER_INVALID_ORDER_CAPACITY"
        )

    open_orders = _fetch_open_orders(
        credentials, native
    )

    if len(open_orders) + len(children) > maximum:
        raise ValueError(
            "ASTER_MAX_OPEN_ORDERS"
        )
