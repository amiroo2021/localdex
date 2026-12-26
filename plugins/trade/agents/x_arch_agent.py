"""Arch Prime perpetual futures adapter.

All ladder allocation is delegated to central LadderMath.
Arch wire quantities are integer lots; prices are atoms per lot.
"""

from __future__ import annotations

from plugins.trade.canonical import native_funding_text

import fcntl
import hashlib
import json
import os
import re
import struct
import time
import uuid

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction

import requests
from coincurve import PrivateKey, PublicKeyXOnly
from dotenv import dotenv_values

from paths import (
    env_file,
    journal_path,
    open_private_lock,
    read_private_text,
    atomic_write_text,
)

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
    make_success,
    make_failure,
    normalize_balance,
)

from ..ladder_math import (
    prepare_futures_ladder_plan,
    confirmed_futures_children,
    seal_confirmed_futures_plan,
)

from ..ladder_progress import emit_progress


name = "arch"

API_BASE = "https://perps.arch.network"
TIMEOUT = 20

MAX_OPEN_ORDERS = 50
MAX_BATCH_ACTIONS = 64
MAX_PRICE_ATOMS = 2 ** 40

RESTING_EXPIRY_MS = 119 * 86400 * 1000
MARKET_EXPIRY_MS = 60000

CREDENTIAL_PATTERN = re.compile(
    r"^ARCH_([A-Z][A-Z0-9_]*)_(ACCOUNT|PRIVATEKEY)$"
)

GET_ENDPOINTS = {
    "/health",
    "/v2/info",
    "/v2/markets",
    "/v2/account",
    "/v2/api-keys",
    "/v2/orders/by-nonce",
    "/v2/orders/history",
    "/v2/fills",
}

POST_ENDPOINTS = {
    "/v2/batch",
}


class ArchAPIError(RuntimeError):

    def __init__(self, status=None, code=None):
        self.status = status
        self.code = (
            code
            if isinstance(code, str)
            and re.fullmatch(r"[a-z][a-z0-9_]{0,47}", code)
            else "api_error"
        )

        super().__init__(
            f"ARCH_API_ERROR: {self.code}; HTTP={status}"
        )


def _decimal(value):
    result = Decimal(str(value))

    if not result.is_finite():
        raise ValueError("ARCH_INVALID_DECIMAL")

    return result


def _fmt(value):
    result = format(_decimal(value), "f")

    if "." in result:
        result = result.rstrip("0").rstrip(".")

    return result or "0"


def _integer(value):
    number = _decimal(value)

    if number != number.to_integral_value():
        raise ValueError("ARCH_NON_INTEGER_VALUE")

    return int(number)


def _hex32(value):
    value = str(value or "").strip().lower().removeprefix("0x")

    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("ARCH_INVALID_KEY_FORMAT")

    return value


def _credential_map():
    path = env_file()

    if not path.is_file():
        return {}

    found = {}

    for key, value in dotenv_values(
        path, interpolate=False
    ).items():

        match = CREDENTIAL_PATTERN.fullmatch(
            str(key).upper()
        )

        if match:
            alias, field = match.groups()

            found.setdefault(alias.lower(), {})[
                field.lower()
            ] = str(value or "").strip()

    return {
        alias: row
        for alias, row in found.items()
        if row.get("account") and row.get("privatekey")
    }


def list_accounts():
    return sorted(_credential_map())


def _credentials(account):
    alias = str(account or "").strip().lower()
    row = _credential_map().get(alias)

    if not row:
        raise ValueError("MISSING_ARCH_CREDENTIALS")

    try:
        owner = _hex32(row["account"])
        secret = bytes.fromhex(_hex32(row["privatekey"]))

        signer = PublicKeyXOnly.from_secret(
            secret
        ).format().hex()

        PublicKeyXOnly(bytes.fromhex(owner))

        if signer == owner:
            raise ValueError("ARCH_OWNER_KEY_FORBIDDEN")

    except Exception:
        raise ValueError(
            "ARCH_INVALID_TRADING_CREDENTIALS"
        ) from None

    return {
        "alias": alias,
        "account": owner,
        "secret": secret,
        "signer": signer,
    }


def capabilities():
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


def _request(method, path, payload=None):

    allowed = (
        GET_ENDPOINTS if method == "GET"
        else POST_ENDPOINTS if method == "POST"
        else set()
    )

    if path not in allowed:
        raise ValueError("ARCH_ENDPOINT_FORBIDDEN")

    kwargs = {
        "timeout": TIMEOUT,
        "allow_redirects": False,
        "headers": {
            "Accept": "application/json",
            "User-Agent": "LocalDex-Arch/1.0",
        },
    }

    if method == "GET":
        kwargs["params"] = payload or {}
    else:
        kwargs["json"] = payload

    try:
        with requests.Session() as session:
            session.trust_env = False

            response = session.request(
                method, API_BASE + path, **kwargs
            )

    except requests.RequestException:
        raise ArchAPIError(
            code="transport_uncertain"
        ) from None

    try:
        data = response.json()
    except Exception:
        raise ArchAPIError(
            response.status_code,
            "invalid_response",
        ) from None

    if not 200 <= response.status_code < 300:
        raise ArchAPIError(
            response.status_code,
            data.get("error")
            if isinstance(data, dict)
            else None,
        )

    return data


def _get(path, params=None):
    return _request("GET", path, params)


def _post(path, payload):
    return _request("POST", path, payload)


def _context():

    info = _get("/v2/info")
    rows = _get("/v2/markets")

    if info.get("network") != "mainnet":
        raise ValueError("ARCH_NETWORK_MISMATCH")

    exchange = _hex32(info["exchange"])
    decimals = _integer(info["collateral_decimals"])

    if not 0 <= decimals <= 18:
        raise ValueError("ARCH_INVALID_COLLATERAL_DECIMALS")

    if not isinstance(rows, list):
        raise ValueError("ARCH_INVALID_MARKETS")

    markets = {}

    for row in rows:
        market_id = _integer(row["market"])

        if market_id in markets:
            raise ValueError("ARCH_DUPLICATE_MARKET_ID")

        markets[market_id] = row

    return {
        "exchange": exchange,
        "decimals": decimals,
        "scale": Decimal(10) ** decimals,
        "markets": markets,
    }


def _account(credentials):

    data = _get(
        "/v2/account",
        {"account": credentials["account"]},
    )

    if (
        data.get("account") != credentials["account"]
        or not isinstance(data.get("positions"), list)
        or not isinstance(data.get("orders"), list)
    ):
        raise ValueError("ARCH_INVALID_ACCOUNT_RESPONSE")

    return data


def _check_key(credentials):

    data = _get(
        "/v2/api-keys",
        {"account": credentials["account"]},
    )

    for key in data.get("keys", []):

        if key.get("public_key") != credentials["signer"]:
            continue

        expiry = _integer(key["valid_until_ms"])

        if (
            key.get("expired")
            or expiry <= time.time_ns() // 1_000_000
        ):
            raise ValueError("ARCH_API_KEY_EXPIRED")

        return expiry

    raise ValueError("ARCH_API_KEY_NOT_AUTHORIZED")


def _base(market):
    return str(market["symbol"]).removesuffix("-PERP")


def _find_market(ctx, requested):

    token = str(requested or "").strip().upper()

    matches = [
        row for row in ctx["markets"].values()
        if token in {
            str(row["symbol"]).upper(),
            _base(row).upper(),
        }
    ]

    if len(matches) != 1:
        raise ValueError(
            "ARCH_INSTRUMENT_NOT_FOUND_OR_AMBIGUOUS"
        )

    return matches[0]


def _lot_factor(market):
    factor = _integer(market["lots_per_unit"])

    if factor <= 0:
        raise ValueError("ARCH_INVALID_LOT_FACTOR")

    return factor


def _size_step(market):

    factor = _lot_factor(market)
    result = Decimal(1) / Decimal(factor)

    if Fraction(result) != Fraction(1, factor):
        raise ValueError(
            "ARCH_UNSUPPORTED_NONDECIMAL_LOT_GRID"
        )

    return result


def _price_tick(ctx, market):
    return Decimal(_lot_factor(market)) / ctx["scale"]


def _size(market, lots):
    return _decimal(lots) / Decimal(_lot_factor(market))


def _price(ctx, market, atoms):
    return (
        _decimal(atoms)
        * _lot_factor(market)
        / ctx["scale"]
    )


def _money(ctx, atoms):
    return _decimal(atoms) / ctx["scale"]


def _wire_lots(market, size):

    value = Fraction(_decimal(size)) * _lot_factor(market)

    if value.denominator != 1:
        raise ValueError("ARCH_INVALID_SIZE_INCREMENT")

    result = value.numerator

    if not 1 <= result <= _integer(market["max_order_lots"]):
        raise ValueError("ARCH_ORDER_SIZE_OUTSIDE_LIMITS")

    return result


def _wire_price(ctx, market, price):

    value = (
        Fraction(_decimal(price))
        * Fraction(ctx["scale"])
        / _lot_factor(market)
    )

    if value.denominator != 1:
        raise ValueError("ARCH_INVALID_PRICE_INCREMENT")

    result = value.numerator

    if not 1 <= result <= MAX_PRICE_ATOMS:
        raise ValueError("ARCH_ORDER_PRICE_OUTSIDE_LIMITS")

    return result


def _instrument(ctx, market, requested):

    base = _base(market)

    return CanonicalInstrument(
        requested_symbol=str(requested),
        symbol=base,
        display_name=market["symbol"],
        native_symbol=market["symbol"],
        display_symbol=base,
        base=base,
        quote="aUSD",
        market_type="perp",
        price_increment=_fmt(_price_tick(ctx, market)),
        size_increment=_fmt(_size_step(market)),
        minimum_size=_fmt(_size_step(market)),
        minimum_notional=None,
    )


def _remaining_slots(state):

    used = len(state["orders"])

    for row in state["orders"]:

        exits = row.get("exits")

        if exits is None:
            continue

        if not isinstance(exits, dict):
            raise ValueError("ARCH_UNKNOWN_BRACKET_FORMAT")

        if set(exits) - {"take_profit", "stop_loss"}:
            raise ValueError("ARCH_UNKNOWN_BRACKET_FORMAT")

        for field in ("take_profit", "stop_loss"):
            if _decimal(exits.get(field) or 0) > 0:
                used += 1

    return max(0, MAX_OPEN_ORDERS - used)


def _held_lots(state, market_id):

    rows = [
        row for row in state["positions"]
        if _integer(row["market"]) == market_id
    ]

    if len(rows) > 1:
        raise ValueError("ARCH_DUPLICATE_POSITION")

    return _integer(rows[0]["size"]) if rows else 0


def _risk_capacity(state, market, side):

    market_id = _integer(market["market"])
    direction = 1 if side == "buy" else -1

    held = _held_lots(state, market_id)

    reserved = sum(
        _integer(row["remaining"])
        for row in state["orders"]
        if _integer(row["order"]["market"]) == market_id
        and row["order"]["side"] == side
        and not row["order"]["reduce_only"]
    )

    maximum = _integer(market["max_position_lots"])

    return max(
        0,
        maximum - direction * held - reserved,
    )


def _check_market(market):

    if (market.get("split") or {}).get("closed"):
        raise ValueError("ARCH_MARKET_CLOSED")

    if (
        market.get("marked") is not True
        or _decimal(market.get("mark_price", 0)) <= 0
    ):
        raise ValueError("ARCH_MARK_UNAVAILABLE")

    age = (
        time.time_ns() // 1_000_000
        - _integer(market["mark_at_ms"])
    )

    if age > 15000 or age < -5000:
        raise ValueError("ARCH_STALE_MARK")


def _snapshot(ctx, market, state, account, side):

    tick = _price_tick(ctx, market)
    step = _size_step(market)

    return {
        "symbol": market["symbol"],
        "account": str(account).lower(),
        "market_id": _integer(market["market"]),
        "lots_per_unit": _lot_factor(market),
        "collateral_decimals": ctx["decimals"],
        "exchange_domain": ctx["exchange"],

        "price_increment": _fmt(tick),
        "size_increment": _fmt(step),

        "minimum_size": _fmt(step),

        "maximum_size": _fmt(
            _size(market, market["max_order_lots"])
        ),

        "minimum_notional": "0",

        "minimum_limit_price": _fmt(tick),
        "maximum_limit_price": _fmt(
            tick * MAX_PRICE_ATOMS
        ),

        "minimum_orders": 1,
        "maximum_orders": _remaining_slots(state),

        "maximum_total_volume": _fmt(
            _size(
                market,
                _risk_capacity(state, market, side),
            )
        ),

        "mark_price": _fmt(
            _price(ctx, market, market["mark_price"])
        ),

        "price_rounding": "nearest",
        "single_order": "midpoint",
        "allow_duplicate_prices": True,
    }


def ladder_constraints(request):

    account = str(request["account"]).lower()
    credentials = _credentials(account)

    side = str(request["side"]).lower()

    if side not in {"buy", "sell"}:
        raise ValueError("INVALID_SIDE")

    ctx = _context()
    requested = str(request["symbol"]).upper()

    native = str(
        request.get("native_symbol")
        or request.get("exchange_instrument")
        or requested
    ).upper()

    market = _find_market(ctx, native)

    if requested not in {
        market["symbol"].upper(),
        _base(market).upper(),
    }:
        raise ValueError("ARCH_INSTRUMENT_IDENTITY_MISMATCH")

    _check_market(market)

    return _snapshot(
        ctx,
        market,
        _account(credentials),
        account,
        side,
    )


def finalize_ladder_plan(plan, request):

    finalized = dict(plan)

    maximum = _decimal(
        finalized["instrument"]["maximum_total_volume"]
    )

    if _decimal(finalized["allocated_volume"]) > maximum:
        raise ValueError(
            "ARCH_MAXIMUM_POSITION_VOLUME_EXCEEDED"
        )

    finalized["_arch_plan_id"] = uuid.uuid4().hex

    return seal_confirmed_futures_plan(
        finalized, request
    )


def _plan_ladder(request):

    routed = dict(request, exchange=name)

    return finalize_ladder_plan(
        prepare_futures_ladder_plan(
            routed,
            ladder_constraints(routed),
        ),
        routed,
    )


def _balance(account, ctx, state):

    unit = "aUSD"

    equity = _money(ctx, state["equity"])

    balance = _money(
        ctx,
        _decimal(state["settled"])
        + _decimal(state["pending"]),
    )

    if "cash_withdrawable" in state:
        withdrawable = _money(
            ctx, state["cash_withdrawable"]
        )
    else:
        withdrawable = min(
            _money(ctx, state["free_collateral"]),
            _money(
                ctx,
                _decimal(state["settled"])
                + min(Decimal(0), _decimal(state["pending"])),
            ),
        )

    margin = _money(ctx, state["initial_margin"])
    position_value = Decimal(0)

    for row in state["positions"]:

        position_value += _money(
            ctx,
            abs(_decimal(row["size"]))
            * _decimal(row["mark_price"]),
        )

        if row.get("isolated"):
            margin += _money(ctx, row["margin"])

    return make_success(
        "balance", name, account,

        balance=normalize_balance(balance, unit),

        portfolio_summary=CanonicalPortfolioSummary(
            account_value=normalize_balance(equity, unit).value,

            withdrawable=normalize_balance(
                max(Decimal(0), withdrawable), unit
            ).value,

            margin_used=normalize_balance(
                margin, unit
            ).value,

            total_position_value=normalize_balance(
                position_value, unit
            ).value,

            unit=unit,
        ),
    )


def _classification(row):

    order = row["order"]
    kind = order["kind"]
    reducing = order["reduce_only"]

    if kind["type"] == "limit":
        return "other" if reducing else "entry_limit"

    if kind["type"] == "trigger":

        if not reducing:
            return "trigger"

        take_profit = (
            order["side"] == "sell" and kind["above"]
        ) or (
            order["side"] == "buy" and not kind["above"]
        )

        return "take_profit" if take_profit else "stop_loss"

    return "other"


def _order_price(ctx, market, row):

    order = row["order"]

    atoms = (
        order["kind"]["trigger_price"]
        if order["kind"]["type"] == "trigger"
        else order["limit_price"]
    )

    return _price(ctx, market, atoms)


def _positions(ctx, state):

    result = []

    for row in state["positions"]:

        signed_lots = _integer(row["size"])

        if not signed_lots:
            continue

        market = ctx["markets"][_integer(row["market"])]

        side = "long" if signed_lots > 0 else "short"
        closing_side = "sell" if side == "long" else "buy"

        tp, sl = [], []

        for resting in state["orders"]:

            order = resting["order"]

            if (
                _integer(order["market"]) != _integer(row["market"])
                or order["side"] != closing_side
            ):
                continue

            classification = _classification(resting)

            if classification == "take_profit":
                tp.append(_fmt(_order_price(ctx, market, resting)))

            elif classification == "stop_loss":
                sl.append(_fmt(_order_price(ctx, market, resting)))

        pnl = _money(ctx, row["unrealized_pnl"])

        result.append(
            CanonicalPosition(
                funding_amount=native_funding_text(row.get("funding_received"), lambda raw: _fmt(_money(ctx, raw))),
                symbol=_base(market),
                side=side,
                size=_fmt(_size(market, abs(signed_lots))),
                entry_price=_fmt(
                    _price(ctx, market, row["entry_price"])
                ),
                mark=_fmt(
                    _price(ctx, market, row["mark_price"])
                ),
                pnl=_fmt(pnl),
                pnl_usd=_fmt(pnl),
                exchange_instrument=market["symbol"],
                tp=tp[0] if tp and len(set(tp)) == 1 else None,
                sl=sl[0] if sl and len(set(sl)) == 1 else None,
                tp_count=len(tp),
                sl_count=len(sl),
            )
        )

    return result


def _groups(ctx, state):

    groups = defaultdict(list)

    for row in state["orders"]:

        order = row["order"]

        groups[
            (
                _integer(order["market"]),
                order["side"],
                order["kind"]["type"],
                _classification(row),
                order["reduce_only"],
            )
        ].append(row)

    result = []

    for key, items in groups.items():

        market_id, side, kind, classification, reducing = key

        market = ctx["markets"][market_id]

        quantities = [
            _size(market, row["remaining"])
            for row in items
        ]

        prices = [
            _order_price(ctx, market, row)
            for row in items
        ]

        total = sum(quantities, Decimal(0))

        vwap = (
            sum(
                (p * q for p, q in zip(prices, quantities)),
                Decimal(0),
            ) / total
            if total else Decimal(0)
        )

        result.append(
            CanonicalOrderGroup(
                symbol=_base(market),
                exchange_instrument=market["symbol"],
                side=side,
                order_count=len(items),
                total_size=_fmt(total),
                vwap=_fmt(vwap),
                min_price=_fmt(min(prices)),
                max_price=_fmt(max(prices)),
                classification=classification,
                display_type=kind.upper(),
                reduce_only=reducing,

                trigger_price=(
                    _fmt(prices[0])
                    if kind == "trigger"
                    and len(set(prices)) == 1
                    else None
                ),

                limit_price=(
                    _fmt(prices[0])
                    if kind == "limit"
                    and len(set(prices)) == 1
                    else None
                ),

                order_ids=[
                    str(row["id"]) for row in items
                ],
            )
        )

    return sorted(
        result,
        key=lambda item: (
            item.symbol,
            item.side,
            item.classification,
        ),
    )


def _tag(value):
    return hashlib.sha256(
        str(value).encode()
    ).hexdigest()


@contextmanager
def _lock(filename):

    fd = open_private_lock(
        journal_path(name, filename)
    )

    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _reserve_nonces(credentials, count):

    if not 1 <= count <= MAX_BATCH_ACTIONS:
        raise ValueError("ARCH_INVALID_NONCE_COUNT")

    scope = _tag(credentials["signer"])

    with _lock(scope + "-nonce.lock"):

        path = journal_path(
            name, scope + "-nonce.txt"
        )

        try:
            previous = int(read_private_text(path))
        except FileNotFoundError:
            previous = 0

        first = max(
            time.time_ns() // 1000,
            previous + 1,
        )

        last = first + count - 1

        if last >= 2 ** 53:
            raise ValueError("ARCH_NONCE_OVERFLOW")

        atomic_write_text(path, str(last))

        return list(range(first, last + 1))


def _order_borsh(order):

    account = bytes.fromhex(order["account"])

    side = {"buy": 0, "sell": 1}[order["side"]]

    kind = order["kind"]

    code = {
        "market": 0,
        "rfq": 1,
        "limit": 2,
        "trigger": 3,
    }[kind["type"]]

    encoded_kind = struct.pack("<B", code)

    if code == 1:
        encoded_kind += struct.pack(
            "<Q", kind["rfq_id"]
        )

    elif code == 3:
        encoded_kind += struct.pack(
            "<Q?",
            kind["trigger_price"],
            kind["above"],
        )

    return (
        account

        + struct.pack(
            "<HBQ",
            order["market"],
            side,
            order["lots"],
        )

        + encoded_kind

        + struct.pack(
            "<Q?QQQ",
            order["limit_price"],
            order["reduce_only"],
            order["expires_at_ms"],
            order["nonce"],
            order["isolated_margin"],
        )
    )


def _digest(exchange, tag, payload):

    prefix = hashlib.sha256(
        tag.encode("ascii")
    ).digest()

    return hashlib.sha256(
        prefix + prefix
        + bytes.fromhex(exchange)
        + payload
    ).digest()


def _sign_order(credentials, exchange, order):

    digest = _digest(
        exchange,
        "arch-perps/order/v1",
        _order_borsh(order),
    )

    signature = PrivateKey(
        credentials["secret"]
    ).sign_schnorr(digest)

    return {
        **order,
        "signer": credentials["signer"],
        "signature": signature.hex(),
    }


def _order_body(
    credentials,
    market,
    side,
    lots,
    price,
    nonce,
    *,
    reducing=False,
    kind=None,
):

    kind = kind or {"type": "limit"}

    return {
        "account": credentials["account"],
        "market": _integer(market["market"]),
        "side": side,
        "lots": lots,
        "kind": kind,
        "limit_price": price,
        "reduce_only": reducing,

        "expires_at_ms": (
            time.time_ns() // 1_000_000
            + (
                MARKET_EXPIRY_MS
                if kind["type"] == "market"
                else RESTING_EXPIRY_MS
            )
        ),

        "nonce": nonce,
        "isolated_margin": 0,
    }


def _matches_wire(row, child, credentials, key):

    try:
        return (
            key == credentials["signer"]
            and row["account"] == child["account"]
            and _integer(row["nonce"]) == child["nonce"]
            and _integer(row["market"]) == child["market"]
            and row["side"] == child["side"]
            and _integer(row["lots"]) == child["lots"]
            and _integer(row["limit_price"]) == child["limit_price"]
            and row["kind"] == child["kind"]
            and row["reduce_only"] == child["reduce_only"]
        )

    except (KeyError, TypeError, ValueError):
        return False


def _unknown(child, reason="unconfirmed"):

    return {
        "nonce": str(child["nonce"]),
        "status": "unknown",
        "error": reason,
    }


def _accepted(child, status, order_id=None):

    return {
        "nonce": str(child["nonce"]),
        "status": status,
        "order_id": (
            str(order_id)
            if order_id is not None
            else None
        ),
    }


def _receipt(credentials, child, outcome, state):

    if not isinstance(outcome, dict):
        return _unknown(child)

    if outcome.get("skipped") is True:
        return {
            "nonce": str(child["nonce"]),
            "status": "unsubmitted",
        }

    if outcome.get("error"):

        error = ArchAPIError(
            code=outcome["error"]
        ).code

        if error in {
            "nonce_used",
            "internal",
            "busy",
        }:
            return _unknown(child, error)

        return {
            "nonce": str(child["nonce"]),
            "status": "rejected",
            "error": error,
        }

    if outcome.get("status") == "resting":

        order_id = outcome.get("order_id")

        if (
            order_id is not None
            and isinstance(state, dict)
            and state.get("account") == credentials["account"]
        ):

            for row in state.get("orders", []):

                if str(row["id"]) != str(order_id):
                    continue

                if _matches_wire(
                    row["order"],
                    child,
                    credentials,
                    row.get("key"),
                ) and _integer(row["remaining"]) > 0:

                    return _accepted(
                        child, "accepted", order_id
                    )

    if outcome.get("status") == "filled":

        fills = outcome.get("fills")

        if not isinstance(fills, list) or not fills:
            return _unknown(child)

        expected_sign = (
            1 if child["side"] == "buy" else -1
        )

        try:
            if all(
                fill["account"] == credentials["account"]
                and _integer(fill["market"]) == child["market"]
                and expected_sign * _integer(fill["lots"]) > 0
                for fill in fills
            ):

                filled = sum(
                    abs(_integer(fill["lots"]))
                    for fill in fills
                )

                if filled == child["lots"]:

                    report = _accepted(
                        child, "filled",
                        outcome.get("order_id"),
                    )

                    report["average_price_atoms"] = _fmt(
                        sum(
                            (
                                abs(_integer(fill["lots"]))
                                * _decimal(fill["price"])
                                for fill in fills
                            ),
                            Decimal(0),
                        ) / filled
                    )

                    return report

        except (KeyError, TypeError, ValueError):
            pass

    return _unknown(child)


def _reconcile(credentials, child):

    try:
        row = _get(
            "/v2/orders/by-nonce",
            {
                "account": credentials["account"],
                "key": credentials["signer"],
                "nonce": child["nonce"],
            },
        )

        if not _matches_wire(
            row, child, credentials, row.get("key")
        ):
            return _unknown(child, "identity_mismatch")

        state = row.get("state")

        if state in {"open", "triggered"} and row.get("id") is not None:
            return _accepted(
                child, "accepted", row["id"]
            )

        if (
            state == "filled"
            and _integer(row["filled"]) == child["lots"]
        ):
            report = _accepted(
                child, "filled", row.get("id")
            )

            if (
                not row.get("value_missing")
                and row.get("value") is not None
            ):
                report["average_price_atoms"] = _fmt(
                    _decimal(row["value"])
                    / _integer(row["filled"])
                )

            return report

    except ArchAPIError as exc:
        if exc.status in {403, 429}:
            return _unknown(child, "rate_limited")

    except Exception:
        pass

    return _unknown(child)


def _progress(callback, reports, total):

    try:
        emit_progress(
            callback,
            status="submitting",
            placed=sum(
                row["status"] in {"accepted", "filled"}
                for row in reports
            ),
            total=total,
        )
    except Exception:
        pass


def _submit_batch(
    credentials,
    ctx,
    market,
    children,
    callback=None,
    *,
    expected_position=None,
    mark_above=None,
    mark_below=None,
):

    guard = {
        "action": {
            "market": {
                "market": _integer(market["market"]),
                "lots_per_unit": _lot_factor(market),
                "mark_above": mark_above,
                "mark_below": mark_below,
            }
        },
        "stop_if_refused": True,
    }

    actions = [guard]

    if expected_position is not None:
        actions.append({
            "action": {
                "holds": {
                    "market": _integer(market["market"]),
                    "lots": expected_position,
                }
            },
            "stop_if_refused": True,
        })

    guard_count = len(actions)

    actions.extend(
        {
            "action": {
                "order": _sign_order(
                    credentials,
                    ctx["exchange"],
                    child,
                )
            },
            "stop_if_refused": False,
        }
        for child in children
    )

    if not 2 <= len(actions) <= MAX_BATCH_ACTIONS:
        raise ValueError("ARCH_INVALID_BATCH_SIZE")

    _progress(callback, [], len(children))

    blocked = False

    try:
        # The only native placement request.
        response = _post(
            "/v2/batch",
            {"actions": actions},
        )

        outcomes = response.get("outcomes")
        state = response.get("account")

        if (
            isinstance(outcomes, list)
            and len(outcomes) == len(actions)
        ):

            reports = [
                _receipt(
                    credentials,
                    child,
                    outcome,
                    state,
                )
                for child, outcome in zip(
                    children, outcomes[guard_count:]
                )
            ]

        else:
            reports = [
                _unknown(child, "invalid_batch_response")
                for child in children
            ]

    except ArchAPIError as exc:

        blocked = exc.status in {403, 429}

        reports = [
            _unknown(
                child,
                "rate_limited" if blocked else exc.code,
            )
            for child in children
        ]

    except Exception:
        reports = [
            _unknown(child, "transport_uncertain")
            for child in children
        ]

    _progress(callback, reports, len(children))

    if not blocked:

        for index, report in enumerate(reports):

            if report["status"] != "unknown":
                continue

            reconciled = _reconcile(
                credentials,
                children[index],
            )

            if reconciled["status"] != "unknown":
                reports[index] = reconciled

            elif reconciled.get("error") == "rate_limited":
                reports[index] = reconciled
                break

    # Duplicate resting IDs cannot count twice.
    seen = set()

    for index, report in enumerate(reports):

        order_id = report.get("order_id")

        if order_id is None:
            continue

        if report["status"] not in {"accepted", "filled"}:
            continue

        if order_id in seen:
            reports[index] = _unknown(
                children[index],
                "duplicate_exchange_order_id",
            )
        else:
            seen.add(order_id)

    _progress(callback, reports, len(children))

    return reports


def _save_journal(path, record):
    atomic_write_text(
        path,
        json.dumps(
            record,
            sort_keys=True,
            separators=(",", ":"),
        ),
    )


def _handle_ladder(account, request):

    credentials = _credentials(account)

    plan = request.get("confirmed_plan")

    if not isinstance(plan, dict):
        raise ValueError(
            "CONFIRMED_LADDER_PLAN_REQUIRED"
        )

    snapshot = plan["instrument"]
    routed = dict(request, exchange=name)

    prices, sizes = confirmed_futures_children(
        plan, routed, snapshot
    )

    if snapshot["account"] != account:
        raise ValueError("ARCH_CONFIRMED_ACCOUNT_MISMATCH")

    digest = str(plan["_confirmation_digest"])

    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError(
            "ARCH_CONFIRMATION_DIGEST_REQUIRED"
        )

    scope = _tag(credentials["account"])

    with _lock(scope + "-account.lock"):

        journal = journal_path(
            name,
            scope + "-" + digest + ".json",
        )

        if journal.exists():
            raise ValueError(
                "ARCH_CONFIRMATION_ALREADY_EXECUTED"
            )

        _check_key(credentials)

        ctx = _context()

        market = _find_market(
            ctx, snapshot["symbol"]
        )

        explicit_native = str(
            request.get("native_symbol")
            or request.get("exchange_instrument")
            or snapshot["symbol"]
        ).upper()

        if (
            explicit_native != market["symbol"].upper()
            or str(request["symbol"]).upper()
            not in {
                market["symbol"].upper(),
                _base(market).upper(),
            }
            or _integer(market["market"]) != snapshot["market_id"]
            or _lot_factor(market) != snapshot["lots_per_unit"]
            or ctx["decimals"] != snapshot["collateral_decimals"]
            or ctx["exchange"] != snapshot["exchange_domain"]
        ):
            raise ValueError(
                "ARCH_CONFIRMED_INSTRUMENT_CHANGED"
            )

        _check_market(market)

        state = _account(credentials)

        if len(prices) > _remaining_slots(state):
            raise ValueError(
                "ARCH_MAX_OPEN_ORDERS"
            )

        side = str(request["side"]).lower()

        wire_prices = [
            _wire_price(ctx, market, price)
            for price in prices
        ]

        wire_lots = [
            _wire_lots(market, size)
            for size in sizes
        ]

        if sum(wire_lots) > _risk_capacity(
            state, market, side
        ):
            raise ValueError(
                "ARCH_MAX_POSITION_LIMIT"
            )

        # Initial release uses cross-margin entries.
        # Do not silently add to isolated positions.
        for row in state["positions"]:
            if (
                _integer(row["market"]) == snapshot["market_id"]
                and row.get("isolated")
            ):
                raise ValueError(
                    "ARCH_ISOLATED_POSITION_UNSUPPORTED"
                )

        nonces = _reserve_nonces(
            credentials, len(prices)
        )

        children = [
            _order_body(
                credentials,
                market,
                side,
                lots,
                price,
                nonce,
            )
            for price, lots, nonce in zip(
                wire_prices, wire_lots, nonces
            )
        ]

        record = {
            "exchange": name,
            "account_alias": account,
            "operation": "ladder",
            "confirmation_digest": digest,
            "state": "pending",
            "created_at": int(time.time()),
            "children": children,
        }

        # Durable journal before the native POST.
        # No private keys or signatures are written.
        _save_journal(journal, record)

        reports = _submit_batch(
            credentials,
            ctx,
            market,
            children,
            request.get("on_progress"),
        )

        accepted = [
            index for index, report in enumerate(reports)
            if report["status"] in {"accepted", "filled"}
        ]

        unknown = sum(
            row["status"] == "unknown"
            for row in reports
        )

        rejected = sum(
            row["status"] == "rejected"
            for row in reports
        )

        skipped = sum(
            row["status"] == "unsubmitted"
            for row in reports
        )

        verified = len(accepted) == len(children)

        result = CanonicalLadderResult(
            symbol=str(request["symbol"]),
            side=side,
            distribution=str(request["distribution"]),

            requested_order_count=len(children),
            submitted_order_count=len(accepted),

            requested_volume=_fmt(
                request["total_volume"]
            ),

            submitted_volume=_fmt(
                sum(
                    (sizes[index] for index in accepted),
                    Decimal(0),
                )
            ),

            batch_count=1,
            verified=verified,

            partial=(
                not verified and bool(accepted or unknown)
            ),

            status=(
                "success" if verified
                else "unknown" if unknown
                else "partial" if accepted
                else "failed"
            ),

            accepted_child_count=len(accepted),
            rejected_child_count=rejected,
            uncertain_child_count=unknown,
            not_attempted_child_count=skipped,

            child_order_ids=[
                reports[index]["order_id"]
                for index in accepted
                if reports[index].get("order_id") is not None
            ],

            batches=reports,
            rate_limited=any(
                row.get("error") == "rate_limited"
                for row in reports
            ),
        )

        record["state"] = (
            "unresolved" if unknown else "resolved"
        )

        record["result"] = result.to_dict()

        _save_journal(journal, record)

        if verified:
            return make_success(
                "ladder", name, account,
                ladder=result,
            )

        return make_failure(
            "ladder", name, account,
            "ARCH_LADDER_INCOMPLETE",
            (
                "Review the individual order outcomes. "
                "Do not blindly retry the ladder."
            ),
            ladder=result,
        )


def execute(request):

    operation = str(
        request.get("operation") or ""
    ).strip().lower()

    account = str(
        request.get("account") or ""
    ).strip().lower()

    try:

        if operation == "plan_ladder":

            return make_success(
                operation, name, account,
                data={"plan": _plan_ladder(request)},
            )

        if operation == "ladder":

            if request.get("dry_run", False) is not False:
                return make_failure(
                    operation, name, account,
                    "DRY_RUN_UNSUPPORTED",
                    "Simulation is unsupported.",
                )

            return _handle_ladder(account, request)

        if operation in {
            "new_order",
            "market_order",
            "cancel_orders",
            "cancel_order_group",
            "close_position",
            "set_tp",
            "set_sl",
        }:

            if request.get("dry_run", False) is not False:
                return make_failure(
                    operation, name, account,
                    "DRY_RUN_UNSUPPORTED",
                    "Simulation is unsupported.",
                )

            return _handle_write(
                operation, account, request
            )

        supported = {
            "balance",
            "positions_orders",
            "positions_management",
            "list_instruments",
            "resolve_instrument",
            "market_price",
        }

        if operation not in supported:
            return make_failure(
                operation, name, account,
                "NOT_IMPLEMENTED",
                "Arch operation is not yet enabled.",
            )

        credentials = _credentials(account)
        ctx = _context()

        if operation == "balance":
            return _balance(
                account, ctx, _account(credentials)
            )

        if operation in {
            "positions_orders",
            "positions_management",
        }:

            state = _account(credentials)
            positions = _positions(ctx, state)

            if operation == "positions_management":
                return make_success(
                    operation, name, account,
                    positions=positions,
                )

            return make_success(
                operation, name, account,
                positions=positions,
                open_order_count=len(state["orders"]),
                order_groups=_groups(ctx, state),
            )

        if operation == "list_instruments":

            query = str(
                request.get("query")
                or request.get("symbol")
                or ""
            ).upper()

            instruments = []

            for row in ctx["markets"].values():

                if query not in row["symbol"].upper():
                    continue

                try:
                    instruments.append(
                        _instrument(
                            ctx, row, row["symbol"]
                        ).to_dict()
                    )
                except (KeyError, ValueError):
                    continue

            return make_success(
                operation, name, account,
                data={
                    "instruments": sorted(
                        instruments,
                        key=lambda row: row["native_symbol"],
                    )
                },
            )

        requested = (
            request.get("symbol")
            or request.get("requested_symbol")
        )

        row = _find_market(ctx, requested)

        instrument = _instrument(
            ctx, row, requested
        )

        if operation == "resolve_instrument":

            return make_success(
                operation, name, account,
                instrument=instrument,
            )

        fields = instrument.to_dict()

        fields["market"] = row["symbol"]

        fields["mark_price"] = _fmt(
            _price(ctx, row, row["mark_price"])
        )

        fields["oracle_price"] = _fmt(
            _price(ctx, row, row["index_price"])
        )

        fields["price"] = fields["mark_price"]

        if row.get("funding_rate_ppm_per_hour") is not None:

            fields["funding_rate"] = _fmt(
                _decimal(row["funding_rate_ppm_per_hour"])
                / Decimal(1000000)
            )

        if row.get("volume_24h") is not None:

            fields["volume_24h_quote"] = _fmt(
                _money(ctx, row["volume_24h"])
            )

        return make_success(
            operation, name, account,
            market_price=CanonicalMarketPrice(
                **fields
            ),
        )

    except ArchAPIError as exc:

        return make_failure(
            operation, name, account,
            "ARCH_API_ERROR",
            str(exc),
        )

    except Exception as exc:

        message = str(exc)

        safe_message = (
            message
            if message.startswith(
                (
                    "ARCH_",
                    "INVALID_",
                    "CONFIRMED_",
                    "MISSING_",
                    "INSUFFICIENT_",
                )
            ) and len(message) < 250

            else type(exc).__name__
        )

        return make_failure(
            operation, name, account,
            "ARCH_REQUEST_ERROR",
            safe_message,
        )


# =====================================================
# Native cancellation and position management
# =====================================================

def _bool(value):

    if value is None or value is False:
        return False

    if value is True:
        return True

    text = str(value).strip().lower()

    if text in {"false", "0"}:
        return False

    if text in {"true", "1"}:
        return True

    raise ValueError("ARCH_INVALID_BOOLEAN")


def _resolve_request_market(ctx, request):

    requested = str(
        request.get("symbol") or ""
    ).upper()

    native = str(
        request.get("native_symbol")
        or request.get("exchange_instrument")
        or ""
    ).upper()

    market = _find_market(
        ctx, native or requested
    )

    if native and native != market["symbol"].upper():
        raise ValueError(
            "ARCH_CONFIRMED_INSTRUMENT_CHANGED"
        )

    if requested not in {
        market["symbol"].upper(),
        _base(market).upper(),
    }:
        raise ValueError(
            "ARCH_INSTRUMENT_IDENTITY_MISMATCH"
        )

    return market


def _position_direction(value):

    value = str(value or "").lower()

    if value in {"buy", "long"}:
        return "long"

    if value in {"sell", "short"}:
        return "short"

    raise ValueError("ARCH_POSITION_SIDE_REQUIRED")


def _target_lots(state, market, direction):

    lots = _held_lots(
        state, _integer(market["market"])
    )

    if lots == 0:
        raise ValueError("ARCH_POSITION_NOT_FOUND")

    if (lots > 0) != (direction == "long"):
        raise ValueError("ARCH_POSITION_SIDE_CHANGED")

    return lots


def _assert_cross_entry(state, market):

    market_id = _integer(market["market"])

    for row in state["positions"]:

        if (
            _integer(row["market"]) == market_id
            and row.get("isolated")
        ):
            raise ValueError(
                "ARCH_ISOLATED_POSITION_UNSUPPORTED"
            )


def _write_journal(credentials, operation, request, payload):

    request_id = str(
        request.get("request_id") or uuid.uuid4().hex
    )

    scope = _tag(credentials["account"])

    digest = _tag(
        operation + ":" + request_id
    )

    path = journal_path(
        name,
        scope + "-" + digest + ".json",
    )

    if path.exists():
        raise ValueError(
            "ARCH_CONFIRMATION_ALREADY_EXECUTED"
        )

    record = {
        "exchange": name,
        "account_alias": credentials["alias"],
        "operation": operation,
        "state": "pending",
        "created_at": int(time.time()),
        "payload": payload,
    }

    _save_journal(path, record)

    return path, record


def _finish_write(path, record, result, unresolved=False):

    record["state"] = (
        "unresolved" if unresolved else "resolved"
    )

    record["updated_at"] = int(time.time())
    record["result"] = result.to_dict()

    _save_journal(path, record)


def _cancel_body(credentials, exchange, order_id):

    order_id = _integer(order_id)

    if not 0 <= order_id < 2 ** 64:
        raise ValueError("ARCH_INVALID_ORDER_ID")

    payload = {
        "account": credentials["account"],
        "order_id": order_id,
    }

    encoded = (
        bytes.fromhex(payload["account"])
        + struct.pack("<Q", order_id)
    )

    digest = _digest(
        exchange,
        "arch-perps/cancel/v1",
        encoded,
    )

    return {
        **payload,

        "signer": credentials["signer"],

        "signature": PrivateKey(
            credentials["secret"]
        ).sign_schnorr(digest).hex(),
    }


def _cancel_exact(
    credentials,
    ctx,
    order_ids,
    state=None,
):

    ids = list(dict.fromkeys(
        str(_integer(value))
        for value in order_ids
    ))

    if state is None:
        state = _account(credentials)

    initial_open = {
        str(row["id"])
        for row in state["orders"]
    }

    targets = [
        order_id for order_id in ids
        if order_id in initial_open
    ]

    absent = set(ids) - initial_open
    cancelled = set()
    batches = []

    rate_limited = False
    latest_state = state

    for offset in range(
        0, len(targets), MAX_BATCH_ACTIONS
    ):

        chunk = targets[
            offset:offset + MAX_BATCH_ACTIONS
        ]

        actions = [
            {
                "action": {
                    "cancel": _cancel_body(
                        credentials,
                        ctx["exchange"],
                        order_id,
                    )
                },
                "stop_if_refused": False,
            }
            for order_id in chunk
        ]

        batch = {
            "targeted": len(chunk),
            "acknowledged": 0,
        }

        try:
            response = _post(
                "/v2/batch",
                {"actions": actions},
            )

            outcomes = response.get("outcomes")
            returned_state = response.get("account")

            if (
                isinstance(outcomes, list)
                and len(outcomes) == len(chunk)
            ):

                for order_id, outcome in zip(
                    chunk, outcomes
                ):

                    if outcome == {}:
                        cancelled.add(order_id)
                        batch["acknowledged"] += 1

            if (
                isinstance(returned_state, dict)
                and returned_state.get("account")
                == credentials["account"]
                and isinstance(
                    returned_state.get("orders"), list
                )
            ):

                latest_state = returned_state

            batches.append(batch)

        except ArchAPIError as exc:

            rate_limited = exc.status in {403, 429}

            batch["error"] = exc.code
            batches.append(batch)

            # Never replay uncertain cancellation.
            break

        except Exception:

            batch["error"] = "transport_uncertain"
            batches.append(batch)
            break

    if targets and not rate_limited:

        try:
            latest_state = _account(credentials)
        except Exception:
            pass

    current_open = {
        str(row["id"])
        for row in latest_state["orders"]
    }

    absent.update(set(ids) - current_open)

    return {
        "targeted": len(ids),
        "cancelled": len(cancelled),
        "absent": len(absent),
        "remaining": len(ids) - len(absent),
        "verified": len(absent) == len(ids),
        "batches": batches,
        "rate_limited": rate_limited,
    }


def _cancel_scope(row, side, order_type):

    order = row["order"]
    kind = order["kind"]["type"]
    classification = _classification(row)

    if side != "all" and order["side"] != side:
        return False

    if order_type == "all":
        return True

    if order_type in {
        "tp", "take_profit", "take_profit_market"
    }:
        return classification == "take_profit"

    if order_type in {
        "sl", "stop_loss", "stop_market"
    }:
        return classification == "stop_loss"

    if order_type in {
        "entry_limit", "trigger", "other"
    }:
        return classification == order_type

    return kind == order_type


def _handle_cancel_group(
    account,
    operation,
    request,
    credentials,
    ctx,
    market,
    state,
):

    side = str(
        request.get("side") or ""
    ).lower()

    kind = str(
        request.get("order_type") or ""
    ).lower()

    if (
        side not in {"buy", "sell", "all"}
        or not kind
    ):
        raise ValueError(
            "ARCH_EXACT_CANCEL_SCOPE_REQUIRED"
        )

    market_id = _integer(market["market"])

    matches = [
        row for row in state["orders"]
        if _integer(row["order"]["market"]) == market_id
        and _cancel_scope(row, side, kind)
    ]

    selected = request.get("order_ids")

    if selected is not None:

        if not isinstance(selected, (list, tuple)):
            raise ValueError(
                "ARCH_INVALID_CANCEL_ORDER_IDS"
            )

        ids = list(dict.fromkeys(
            str(_integer(value))
            for value in selected
        ))

        matching_ids = {
            str(row["id"])
            for row in matches
        }

        all_open = {
            str(row["id"])
            for row in state["orders"]
        }

        if (
            set(ids) & all_open
        ) - matching_ids:
            raise ValueError(
                "ARCH_CANCEL_SCOPE_MISMATCH"
            )

    else:

        if kind == "limit" and len({
            _classification(row)
            for row in matches
        }) > 1:
            raise ValueError(
                "ARCH_AMBIGUOUS_LIMIT_CANCEL_GROUP"
            )

        ids = [
            str(row["id"])
            for row in matches
        ]

    path, record = _write_journal(
        credentials, operation, request,
        {
            "market": market_id,
            "order_ids": ids,
        },
    )

    summary = _cancel_exact(
        credentials, ctx, ids, state
    )

    result = CanonicalCancelGroupResult(
        symbol=str(request["symbol"]),
        side=side,

        targeted_order_count=summary["targeted"],
        cancelled_order_count=summary["cancelled"],
        confirmed_absent_count=summary["absent"],
        remaining_target_count=summary["remaining"],

        verified=summary["verified"],

        partial=(
            not summary["verified"]
            and summary["absent"] > 0
        ),

        status=(
            "success" if summary["verified"]
            else "partial" if summary["absent"]
            else "unknown"
        ),

        batch_count=len(summary["batches"]),
        batches=summary["batches"],

        requested_cancel_count=summary["targeted"],
        verified_cancel_count=summary["absent"],
        rate_limited=summary["rate_limited"],
    )

    _finish_write(
        path, record, result,
        unresolved=not result.verified,
    )

    if result.verified:
        return make_success(
            operation, name, account,
            cancel_group=result,
        )

    return make_failure(
        operation, name, account,
        "ARCH_CANCEL_INCOMPLETE",
        "Some targeted orders remain unconfirmed.",
        cancel_group=result,
    )


def _handle_new_order(
    account,
    operation,
    request,
    credentials,
    ctx,
    market,
    state,
):

    side = str(request.get("side") or "").lower()

    if side not in {"buy", "sell"}:
        raise ValueError("INVALID_SIDE")

    kind = str(
        request.get("order_type")
        or request.get("type")
        or (
            "market"
            if operation == "market_order"
            else "limit"
        )
    ).lower()

    if kind not in {"market", "limit"}:
        raise ValueError("ARCH_INVALID_ORDER_TYPE")

    volume = _decimal(
        request.get("volume")
        or request.get("size")
        or request.get("quantity")
    )

    lots = _wire_lots(market, volume)

    price = (
        _decimal(request["price"])
        if kind == "limit"
        else Decimal(0)
    )

    price_atoms = (
        _wire_price(ctx, market, price)
        if kind == "limit"
        else 0
    )

    reducing = _bool(
        request.get(
            "reduce_only",
            request.get("reduceOnly", False),
        )
    )

    _check_market(market)

    held = None

    if reducing:

        direction = (
            "long" if side == "sell" else "short"
        )

        held = _target_lots(
            state, market, direction
        )

        if lots > abs(held):
            raise ValueError(
                "ARCH_REDUCE_SIZE_EXCEEDS_POSITION"
            )

    else:

        _assert_cross_entry(state, market)

        if lots > _risk_capacity(
            state, market, side
        ):
            raise ValueError(
                "ARCH_MAX_POSITION_LIMIT"
            )

    if (
        kind == "limit"
        and _remaining_slots(state) < 1
    ):
        raise ValueError("ARCH_MAX_OPEN_ORDERS")

    nonce = _reserve_nonces(credentials, 1)[0]

    child = _order_body(
        credentials,
        market,
        side,
        lots,
        price_atoms,
        nonce,
        reducing=reducing,
        kind={"type": kind},
    )

    path, record = _write_journal(
        credentials, operation, request,
        {"order": child},
    )

    reports = _submit_batch(
        credentials,
        ctx,
        market,
        [child],
        expected_position=held,
    )

    report = reports[0]

    verified = report["status"] in {
        "accepted", "filled"
    }

    submitted_price = price

    if (
        kind == "market"
        and report.get("average_price_atoms") is not None
    ):
        submitted_price = _price(
            ctx,
            market,
            report["average_price_atoms"],
        )

    result = CanonicalOrderResult(
        symbol=str(request["symbol"]),
        side=side,
        order_type=kind,
        requested_volume=_fmt(volume),
        requested_price=_fmt(price),

        submitted_volume=(
            _fmt(volume) if verified else "0"
        ),

        submitted_price=(
            _fmt(submitted_price)
            if verified else "0"
        ),

        verified=verified,
        status=report["status"],
        exchange_order_id=report.get("order_id"),
        client_order_id=str(nonce),
    )

    record["reports"] = reports

    _finish_write(
        path, record, result,
        unresolved=report["status"] == "unknown",
    )

    if verified:
        return make_success(
            operation, name, account,
            order=result,
        )

    return make_failure(
        operation, name, account,
        "ARCH_ORDER_NOT_VERIFIED",
        "Order was rejected or remains unconfirmed.",
        order=result,
        data={"report": report},
    )


def _split_position_lots(market, signed_lots):

    lots = abs(signed_lots)
    maximum = _integer(market["max_order_lots"])

    if maximum <= 0:
        raise ValueError("ARCH_INVALID_ORDER_LIMIT")

    count, remainder = divmod(lots, maximum)

    children = (
        [maximum] * count
        + ([remainder] if remainder else [])
    )

    # Native batch reserves two actions for guards.
    if not 1 <= len(children) <= MAX_BATCH_ACTIONS - 2:
        raise ValueError(
            "ARCH_POSITION_TOO_LARGE_FOR_ONE_BATCH"
        )

    return children


def _handle_close_position(
    account,
    request,
    credentials,
    ctx,
    market,
    state,
):

    direction = _position_direction(request.get("side"))

    held = _target_lots(
        state, market, direction
    )

    _check_market(market)

    sizes = _split_position_lots(
        market, held
    )

    nonces = _reserve_nonces(
        credentials, len(sizes)
    )

    side = "sell" if held > 0 else "buy"

    children = [
        _order_body(
            credentials,
            market,
            side,
            lots,
            0,
            nonce,
            reducing=True,
            kind={"type": "market"},
        )
        for lots, nonce in zip(sizes, nonces)
    ]

    path, record = _write_journal(
        credentials, "close_position", request,
        {
            "expected_position": held,
            "orders": children,
        },
    )

    reports = _submit_batch(
        credentials,
        ctx,
        market,
        children,
        expected_position=held,
    )

    remaining = None

    try:
        refreshed = _account(credentials)

        remaining = _held_lots(
            refreshed,
            _integer(market["market"]),
        )

    except Exception:
        pass

    verified = remaining == 0

    rejected = all(
        row["status"] in {"rejected", "unsubmitted"}
        for row in reports
    )

    result = CanonicalPositionActionResult(
        operation="close_position",
        symbol=str(request["symbol"]),
        verified=verified,

        status=(
            "success" if verified
            else "rejected" if rejected
            else "unknown"
        ),

        current_side=(
            "long" if remaining and remaining > 0
            else "short" if remaining and remaining < 0
            else direction
        ),

        current_size=(
            _fmt(_size(market, abs(remaining)))
            if remaining is not None else None
        ),
    )

    record["reports"] = reports

    _finish_write(
        path, record, result,
        unresolved=not verified and not rejected,
    )

    if verified:
        return make_success(
            "close_position", name, account,
            position_action=result,
            data={"reports": reports},
        )

    return make_failure(
        "close_position", name, account,
        "ARCH_CLOSE_NOT_VERIFIED",
        "Position closure was not confirmed.",
        position_action=result,
        data={"reports": reports},
    )


def _protection_rows(state, market, direction, operation):

    market_id = _integer(market["market"])

    classification = (
        "take_profit"
        if operation == "set_tp"
        else "stop_loss"
    )

    side = "sell" if direction == "long" else "buy"

    return [
        row for row in state["orders"]
        if _integer(row["order"]["market"]) == market_id
        and row["order"]["side"] == side
        and _classification(row) == classification
    ]


def _protection_present(
    state,
    market,
    direction,
    operation,
    expected_ids,
    price_atoms,
):

    held = _held_lots(
        state, _integer(market["market"])
    )

    if not held or (
        (held > 0) != (direction == "long")
    ):
        return False

    selected = [
        row for row in _protection_rows(
            state, market, direction, operation
        )
        if str(row["id"]) in expected_ids
    ]

    return (
        {str(row["id"]) for row in selected}
        == expected_ids

        and all(
            _integer(
                row["order"]["kind"]["trigger_price"]
            ) == price_atoms
            for row in selected
        )

        and sum(
            _integer(row["remaining"])
            for row in selected
        ) >= abs(held)
    )


def _handle_protection(
    account,
    operation,
    request,
    credentials,
    ctx,
    market,
    state,
):

    direction = _position_direction(
        request.get("side")
    )

    held = _target_lots(
        state, market, direction
    )

    price = _decimal(request["price"])

    if price < 0:
        raise ValueError(
            "ARCH_INVALID_PROTECTION_PRICE"
        )

    old_rows = _protection_rows(
        state, market, direction, operation
    )

    old_ids = [
        str(row["id"]) for row in old_rows
    ]

    children = []
    reports = []
    trigger = None
    above = None

    if price > 0:

        _check_market(market)

        trigger = _wire_price(
            ctx, market, price
        )

        mark = _integer(market["mark_price"])

        above = (
            direction == "long"
            and operation == "set_tp"
        ) or (
            direction == "short"
            and operation == "set_sl"
        )

        if (
            above and trigger <= mark
        ) or (
            not above and trigger >= mark
        ):
            raise ValueError(
                "ARCH_INVALID_PROTECTION_TRIGGER"
            )

        sizes = _split_position_lots(
            market, held
        )

        # Create and verify replacement before
        # cancelling any existing same-kind protection.
        if len(sizes) > _remaining_slots(state):
            raise ValueError(
                "ARCH_INSUFFICIENT_REPLACEMENT_ORDER_CAPACITY"
            )

        nonces = _reserve_nonces(
            credentials, len(sizes)
        )

        children = [
            _order_body(
                credentials,
                market,
                "sell" if held > 0 else "buy",
                lots,
                0,
                nonce,
                reducing=True,
                kind={
                    "type": "trigger",
                    "trigger_price": trigger,
                    "above": above,
                },
            )
            for lots, nonce in zip(sizes, nonces)
        ]

    path, record = _write_journal(
        credentials, operation, request,
        {
            "market": _integer(market["market"]),
            "new_orders": children,
            "previous_order_ids": old_ids,
        },
    )

    verified = False
    new_ids = set()
    status = "unknown"

    if price == 0:

        cancellation = _cancel_exact(
            credentials, ctx, old_ids, state
        )

        record["cancellation"] = cancellation

        verified = cancellation["verified"]

    else:

        reports = _submit_batch(
            credentials,
            ctx,
            market,
            children,

            expected_position=held,

            mark_below=trigger if above else None,
            mark_above=trigger if not above else None,
        )

        record["reports"] = reports

        _save_journal(path, record)

        all_resting = all(
            row["status"] == "accepted"
            and row.get("order_id") is not None
            for row in reports
        )

        if all_resting:

            new_ids = {
                str(row["order_id"])
                for row in reports
            }

            try:

                refreshed = _account(credentials)

                replacement_verified = _protection_present(
                    refreshed,
                    market,
                    direction,
                    operation,
                    new_ids,
                    trigger,
                )

            except Exception:

                replacement_verified = False

            if replacement_verified:

                cancellation = _cancel_exact(
                    credentials,
                    ctx,
                    old_ids,
                    refreshed,
                )

                record["previous_cancellation"] = cancellation

                if cancellation["verified"]:

                    try:
                        verified = _protection_present(
                            _account(credentials),
                            market,
                            direction,
                            operation,
                            new_ids,
                            trigger,
                        )

                    except Exception:
                        verified = False

        elif all(
            row["status"] in {
                "rejected", "unsubmitted"
            }
            for row in reports
        ):
            status = "rejected"

    if verified:
        status = "success"

    result = CanonicalPositionActionResult(
        operation=operation,
        symbol=str(request["symbol"]),
        verified=verified,
        price=_fmt(price),
        removed=verified and price == 0,
        status=status,

        exchange_order_id=(
            next(iter(new_ids))
            if len(new_ids) == 1
            else None
        ),

        current_side=direction,

        message=(
            None if verified
            else "Review existing and replacement protection."
        ),
    )

    _finish_write(
        path, record, result,
        unresolved=status == "unknown",
    )

    if verified:
        return make_success(
            operation, name, account,
            position_action=result,
        )

    return make_failure(
        operation, name, account,
        "ARCH_PROTECTION_NOT_VERIFIED",
        "Review existing and replacement protection.",
        position_action=result,
        data={"reports": reports},
    )


def _handle_write(operation, account, request):

    credentials = _credentials(account)

    scope = _tag(credentials["account"])

    # Account-wide serialization protects venue capacity
    # across Telegram and WebTrade for this installation.
    with _lock(scope + "-account.lock"):

        _check_key(credentials)

        ctx = _context()

        market = _resolve_request_market(
            ctx, request
        )

        state = _account(credentials)

        if operation in {"new_order", "market_order"}:
            return _handle_new_order(
                account, operation, request,
                credentials, ctx, market, state,
            )

        if operation in {
            "cancel_orders", "cancel_order_group"
        }:
            return _handle_cancel_group(
                account, operation, request,
                credentials, ctx, market, state,
            )

        if operation == "close_position":
            return _handle_close_position(
                account, request,
                credentials, ctx, market, state,
            )

        if operation in {"set_tp", "set_sl"}:
            return _handle_protection(
                account, operation, request,
                credentials, ctx, market, state,
            )

        raise ValueError("ARCH_UNSUPPORTED_OPERATION")
