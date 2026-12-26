"""Blink testnet perpetual futures trading adapter."""

from __future__ import annotations

from plugins.trade.canonical import native_funding_text

import base64
import re
import time

from pathlib import Path
from decimal import Decimal

import base58
import requests

from dotenv import dotenv_values
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
)


name = "blinktest"

API = "https://api.blink.trade/v1"
SEQUENCER = "https://sequencer.blink.trade"

CHAIN_NAME = "BLINK_TESTNET"
CHAIN_ID = 4321

MAX_BATCH = 50
SCHEMA_BATCH_LIMIT = 512
TIMEOUT = 20

from paths import env_file

ENV_FILE = env_file()

CREDENTIAL_PATTERN = re.compile(
    r"^BLINKTEST_([A-Z][A-Z0-9_]*)_(WALLET|PRIVATEKEY)$"
)

GET_ENDPOINTS = {
    "status",
    "info",
    "markets",
    "bbo",
    "account",
    "balances",
    "positions",
    "orders",
    "fills",
    "pnl",
    "transactions",
    "tokens",
    "marketStats",
}


class BlinkTestAPIError(RuntimeError):
    pass


def credential_map():
    accounts = {}

    for key, value in dotenv_values(ENV_FILE).items():
        match = CREDENTIAL_PATTERN.fullmatch(key)

        if match and value:
            account, field = match.groups()
            accounts.setdefault(account.lower(), {})[
                field.lower()
            ] = value.strip()

    return {
        account: values
        for account, values in accounts.items()
        if {"wallet", "privatekey"} <= values.keys()
    }


def list_accounts():
    return sorted(credential_map())


class BlinkSerializer:
    """Schema-driven Borsh encoder."""

    def __init__(self, schema_response):
        self.schema = schema_response["schema"]
        self.types = self.schema["types"]
        self.metadata = self.schema["serde_metadata"]
        self.roots = self.schema["root_type_indices"]

        chain = self.schema["chain_data"]

        if (
            chain["chain_name"] != CHAIN_NAME
            or chain["chain_id"] != CHAIN_ID
        ):
            raise ValueError("BLINKTEST_WRONG_NETWORK")

        self.chain_hash = bytes.fromhex(
            schema_response["chain_hash"].removeprefix("0x")
        )

        if len(self.chain_hash) != 32:
            raise ValueError("BLINKTEST_INVALID_CHAIN_HASH")

    @staticmethod
    def integer(kind, value):
        if isinstance(value, (float, bool)):
            raise ValueError("BLINKTEST_INVALID_INTEGER")

        if isinstance(value, Decimal):
            if value != value.to_integral_value():
                raise ValueError("BLINKTEST_NONINTEGRAL_VALUE")

        return int(value).to_bytes(
            int(kind[1:]) // 8,
            "little",
            signed=kind.startswith("i"),
        )

    def encode(self, ref, value):
        index = ref.get("ByIndex")

        if index is None:
            node = ref["Immediate"]
        else:
            node = self.types[index]

        if node == "Boolean":
            if not isinstance(value, bool):
                raise ValueError("BLINKTEST_INVALID_BOOLEAN")
            return bytes([int(value)])

        if node == "String":
            raw = value.encode("utf-8")
            return len(raw).to_bytes(4, "little") + raw

        tag, spec = next(iter(node.items()))

        if tag == "Integer":
            return self.integer(spec[0], value)

        if tag == "ByteArray":

            if isinstance(value, str):
                if spec["display"] == "Base58":
                    raw = base58.b58decode(value)
                elif spec["display"] == "Hex":
                    raw = bytes.fromhex(
                        value.removeprefix("0x")
                    )
                else:
                    raise ValueError(
                        "BLINKTEST_UNKNOWN_BYTE_FORMAT"
                    )
            else:
                raw = bytes(value)

            if len(raw) != spec["len"]:
                raise ValueError(
                    "BLINKTEST_INVALID_BYTE_LENGTH"
                )

            return raw

        if tag == "Option":
            if value is None:
                return b"\x00"

            return b"\x01" + self.encode(
                spec["value"], value
            )

        if tag == "Tuple":
            fields = spec["fields"]

            if len(fields) == 1:
                return self.encode(
                    fields[0]["value"], value
                )

            return b"".join(
                self.encode(field["value"], item)
                for field, item in zip(
                    fields, value, strict=True
                )
            )

        if tag == "Struct":
            fields = spec["fields"]
            required = {
                f["display_name"] for f in fields
            }

            if set(value) != required:
                raise ValueError(
                    "BLINKTEST_SCHEMA_FIELDS_MISMATCH"
                )

            return b"".join(
                self.encode(
                    field["value"],
                    value[field["display_name"]],
                )
                for field in fields
            )

        if tag in {"Vec", "Array"}:
            body = b"".join(
                self.encode(spec["value"], item)
                for item in value
            )

            if tag == "Array":
                if len(value) != spec["len"]:
                    raise ValueError(
                        "BLINKTEST_INVALID_ARRAY_LENGTH"
                    )
                return body

            return len(value).to_bytes(
                4, "little"
            ) + body

        if tag == "Enum":

            if isinstance(value, str):
                key, item = value, None
            else:
                if len(value) != 1:
                    raise ValueError(
                        "BLINKTEST_INVALID_ENUM"
                    )
                key, item = next(iter(value.items()))

            for i, variant in enumerate(
                spec["variants"]
            ):
                serde_name = None

                if index is not None:
                    metadata = self.metadata[index].get(
                        "fields_or_variants", []
                    )
                    if i < len(metadata):
                        serde_name = metadata[i]["name"]

                if key not in {
                    variant["name"], serde_name
                }:
                    continue

                prefix = bytes([
                    variant["discriminant"]
                ])

                if variant["value"] is None:
                    return prefix

                return prefix + self.encode(
                    variant["value"], item
                )

            raise ValueError(
                "BLINKTEST_UNKNOWN_ENUM_VARIANT"
            )

        raise ValueError(
            "BLINKTEST_UNSUPPORTED_SCHEMA_TYPE"
        )

    def build_signed_transaction(
        self,
        runtime_call,
        signer,
        generation=None,
    ):
        if generation is None:
            generation = time.time_ns() // 1_000_000

        unsigned = {
            "runtime_call": runtime_call,
            "uniqueness": {
                "generation": generation
            },
            "details": {
                "max_priority_fee_bips": 0,
                "max_fee": 100000000,
                "gas_limit": None,
                "chain_hash_fragment": int.from_bytes(
                    self.chain_hash[:8], "little"
                ),
            },
            "address_override": None,
        }

        payload = self.encode(
            {"ByIndex": self.roots[1]},
            {
                "V0": {
                    **unsigned,
                    "chain_hash": self.chain_hash,
                }
            },
        )

        signature = signer.sign(payload)

        signer.public_key().verify(
            signature, payload
        )

        public_key = signer.public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw
        )

        transaction = self.encode(
            {"ByIndex": self.roots[0]},
            {
                "V0": {
                    "signature": signature,
                    "pub_key": public_key,
                    **unsigned,
                }
            },
        )

        return {
            "body": base64.b64encode(
                transaction
            ).decode("ascii")
        }


class BlinkTestClient:

    def __init__(self, account):
        self.account = account.lower()
        credentials = credential_map()[self.account]

        self.owner = credentials["wallet"]
        self.subaccount_id = 0

        if len(base58.b58decode(self.owner)) != 32:
            raise ValueError(
                "BLINKTEST_INVALID_OWNER"
            )

        secret = credentials["privatekey"].removeprefix(
            "0x"
        )

        if not re.fullmatch(
            r"[0-9a-fA-F]{64}", secret
        ):
            raise ValueError(
                "BLINKTEST_INVALID_PRIVATE_KEY"
            )

        self.signer = (
            Ed25519PrivateKey.from_private_bytes(
                bytes.fromhex(secret)
            )
        )

        raw_key = self.signer.public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw
        )

        self.delegate = base58.b58encode(
            raw_key
        ).decode()

        if self.delegate == self.owner:
            raise ValueError(
                "BLINKTEST_OWNER_KEY_NOT_ALLOWED"
            )

        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "LocalDex-BlinkTest/1.0",
            "Accept": "application/json",
        })

        self.serializer = None

    def close(self):
        self.session.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def get(self, endpoint, params=None):
        endpoint = endpoint.strip("/")

        if endpoint not in GET_ENDPOINTS:
            raise ValueError(
                "BLINKTEST_UNSUPPORTED_ENDPOINT"
            )

        response = self.session.get(
            f"{API}/{endpoint}",
            params=params,
            timeout=TIMEOUT,
        )

        if not response.ok:
            raise BlinkTestAPIError(
                f"HTTP_{response.status_code}"
            )

        data = response.json()

        if data.get("code", 200) != 200:
            raise BlinkTestAPIError(
                "BLINKTEST_API_REJECTION"
            )

        return data

    def account_get(self, endpoint, params=None):
        return self.get(
            endpoint,
            {
                **(params or {}),
                "address": self.owner,
                "subaccount_id": self.subaccount_id,
            },
        )

    def load_schema(self):
        response = self.session.get(
            f"{SEQUENCER}/rollup/schema",
            timeout=TIMEOUT,
        )

        response.raise_for_status()

        self.serializer = BlinkSerializer(
            response.json()
        )

        return self.serializer

    def markets(self):
        return self.get(
            "markets",
            {"market_type": "perp"},
        )["markets"]

    def active_orders(self, market_id=None):
        params = {
            "market_type": "perp",
            "status": "active",
            "limit": 100,
        }

        if market_id is not None:
            params["market_id"] = market_id

        seen_cursors = set()
        orders = {}

        while True:
            result = self.account_get(
                "orders", params
            )

            for order in result.get("orders", []):
                orders[str(order["order_id"])] = order

            cursor = result.get("next_cursor")

            if not cursor:
                return list(orders.values())

            if cursor in seen_cursors:
                raise BlinkTestAPIError(
                    "BLINKTEST_REPEATED_CURSOR"
                )

            seen_cursors.add(cursor)
            params["cursor"] = cursor


# BLINKTEST_CANONICAL_V1

import uuid

from decimal import ROUND_DOWN

from ..canonical import (
    CanonicalPortfolioSummary,
    CanonicalPosition,
    CanonicalInstrument,
    make_success,
    make_failure,
    normalize_balance,
)

from ..ladder_math import (
    prepare_futures_ladder_plan,
    seal_confirmed_futures_plan,
    confirmed_futures_children,
)


# Local per-request limit, not an exchange open-order cap.
MAX_LADDER_ORDERS = 512


def _d(value):
    return Decimal(str(value))


def _fmt(value):
    return format(_d(value), "f")


def _floor(value, step):
    return (
        _d(value) / _d(step)
    ).to_integral_value(
        rounding=ROUND_DOWN
    ) * _d(step)


def _quote_scale(market):
    return _d(market["quote_lots_per_quote_unit"])


def _tick(market):
    return (
        _d(market["quote_lots_per_base_unit_per_tick"])
        / _quote_scale(market)
    )


def _step(market):
    return Decimal(1) / _d(
        market["base_lots_per_base_unit"]
    )


def _price(market, ticks):
    return _d(ticks) * _tick(market)


def _size(market, lots):
    return _d(lots) * _step(market)


def _quote(market, lots):
    return _d(lots) / _quote_scale(market)


def _requested_symbol(request):
    value = (
        request.get("requested_symbol")
        or request.get("symbol")
        or request.get("native_symbol")
        or request.get("query")
    )

    if not value:
        raise ValueError("MISSING_SYMBOL")

    return str(value)


def _market(client, symbol):
    query = str(symbol).strip().upper()

    for market in client.markets():

        base = market["symbol"].upper()

        if query in {
            base,
            str(market["market_id"]),
            base + "USDC",
            base + "-USDC",
            base + "/USDC",
            base + "-PERP",
            base + "USDC.P",
        }:
            return market

    raise ValueError("BLINKTEST_MARKET_NOT_FOUND")


def _stats(client, market):
    data = client.get(
        "marketStats",
        {
            "market_type": "perp",
            "market_id": market["market_id"],
        },
    )

    rows = data["market_stats"]

    if len(rows) != 1:
        raise ValueError(
            "BLINKTEST_INVALID_MARKET_STATS"
        )

    return rows[0]


def _instrument(market, requested):
    base = market["symbol"].upper()

    return CanonicalInstrument(
        requested_symbol=str(requested),
        symbol=base,
        display_name=base + "/USDC",
        native_symbol=market["symbol"],
        display_symbol=base,
        base=base,
        quote="USDC",
        market_type="perp",
        price_increment=_fmt(_tick(market)),
        size_increment=_fmt(_step(market)),
        minimum_size=_fmt(
            _size(
                market,
                market["min_size_base_lots"],
            )
        ),
        minimum_notional=_fmt(
            _quote(
                market,
                market["min_order_notional_quote_lots"],
            )
        ),
    )


def _account_state(client):
    data = client.account_get("account")

    rows = [
        row for row in data["subaccounts"]
        if int(row["subaccount_id"])
        == client.subaccount_id
    ]

    if len(rows) != 1:
        raise ValueError(
            "BLINKTEST_SUBACCOUNT_NOT_FOUND"
        )

    return rows[0]


def _balance(client, account):

    state = _account_state(client)

    scale = _d(
        client.get("info")["info"][
            "quote_lots_per_quote_unit"
        ]
    )

    equity = (
        _d(state["equity_quote_lots"]) / scale
    )

    cross = (
        _d(
            state["cross_margin_balance_quote_lots"]
        ) / scale
    )

    available = (
        _d(
            state["available_margin_quote_lots"]
        ) / scale
    )

    margin = (
        _d(
            state["initial_margin_requirement_quote_lots"]
        ) / scale
    )

    transferable = (
        _d(
            state["transferable_margin_quote_lots"]
        ) / scale
    )

    positions = client.account_get(
        "positions"
    )["positions"]

    position_value = sum(
        (
            abs(
                _d(row["position_value_quote_lots"])
            ) / scale
            for row in positions
        ),
        Decimal(0),
    )

    pnl = sum(
        (
            _d(row["unrealized_pnl_quote_lots"]) / scale
            for row in positions
        ),
        Decimal(0),
    )

    return make_success(
        "balance", name, account,

        balance=normalize_balance(
            equity, "USDC"
        ),

        portfolio_summary=CanonicalPortfolioSummary(
            account_value=normalize_balance(
                equity, "USDC"
            ).value,

            withdrawable=None,

            margin_used=normalize_balance(
                margin, "USDC"
            ).value,

            total_position_value=normalize_balance(
                position_value, "USDC"
            ).value,

            unit="USDC",
        ),

        data={
            "equity": _fmt(equity),
            "cross_margin_balance": _fmt(cross),
            "available_balance": _fmt(available),
            "transferable_margin": _fmt(transferable),
            "initial_margin_requirement": _fmt(margin),
            "unrealized_pnl_usdc": _fmt(pnl),
            "network": CHAIN_NAME,
        },
    )


def _order_type(row):
    return re.sub(
        r"[^a-z]",
        "",
        str(row.get("order_type", "")).lower(),
    )


def _position_side(row):
    side = str(row["side"]).lower()

    if side in {"long", "buy", "bid"}:
        return "long"

    if side in {"short", "sell", "ask"}:
        return "short"

    raise ValueError(
        "BLINKTEST_UNKNOWN_POSITION_SIDE"
    )


def _positions(client, orders=None):
    rows = client.account_get(
        "positions"
    )["positions"]

    markets = {
        int(m["market_id"]): m
        for m in client.markets()
    }

    if orders is None:
        orders = client.active_orders()

    result = []

    for row in rows:
        market_id = int(row["market_id"])
        market = markets[market_id]

        quantity = abs(
            _size(
                market,
                row["size_base_lots"],
            )
        )

        if quantity == 0:
            continue

        direction = _position_side(row)

        stats = _stats(client, market)

        tp_values = set()
        sl_values = set()

        tp_count = 0
        sl_count = 0

        for order in orders:

            if int(order["market_id"]) != market_id:
                continue

            if order.get("reduce_only") is not True:
                continue

            side = str(order["side"]).lower()

            if direction == "long":
                if side not in {"ask", "sell"}:
                    continue
            else:
                if side not in {"bid", "buy"}:
                    continue

            kind = _order_type(order)

            trigger = order.get(
                "trigger_price_ticks"
            )

            if kind.startswith("takeprofit"):
                tp_count += 1

                if trigger is not None:
                    tp_values.add(
                        _fmt(_price(market, trigger))
                    )

            elif kind.startswith("stop"):
                sl_count += 1

                if trigger is not None:
                    sl_values.add(
                        _fmt(_price(market, trigger))
                    )

        pnl = _quote(
            market,
            row["unrealized_pnl_quote_lots"],
        )

        result.append(
            CanonicalPosition(
                funding_amount=native_funding_text(row.get("funding_quote_lots"), lambda raw: _fmt(_quote(market, raw))),
                funding_currency=market.get("quote_token") if isinstance(market.get("quote_token"), str) and row.get("funding_quote_lots") not in (None, "") else None,
                symbol=market["symbol"].upper(),
                side=direction,
                size=_fmt(quantity),
                entry_price=_fmt(
                    _price(
                        market,
                        row["entry_price_ticks"],
                    )
                ),
                mark=_fmt(
                    _price(
                        market,
                        stats["mark_price_ticks"],
                    )
                ),
                pnl=_fmt(pnl),
                pnl_usd=_fmt(pnl),
                exchange_instrument=market["symbol"],
                tp=(
                    next(iter(tp_values))
                    if len(tp_values) == 1
                    else None
                ),
                sl=(
                    next(iter(sl_values))
                    if len(sl_values) == 1
                    else None
                ),
                tp_count=tp_count,
                sl_count=sl_count,
            )
        )

    return result


def _constraint_snapshot(
    client, account, request
):
    side = str(request["side"]).lower()

    if side not in {"buy", "sell"}:
        raise ValueError("INVALID_SIDE")

    market = _market(
        client, _requested_symbol(request)
    )

    if market["status"] != "active":
        raise ValueError(
            "BLINKTEST_MARKET_DISABLED"
        )

    stats = _stats(client, market)

    if (
        stats.get("best_bid_price_ticks") is None
        or stats.get("best_ask_price_ticks") is None
    ):
        raise ValueError(
            "BLINKTEST_EMPTY_ORDERBOOK"
        )

    tick = _tick(market)
    step = _step(market)

    minimum_size = _size(
        market,
        market["min_size_base_lots"],
    )

    minimum_notional = _quote(
        market,
        market["min_order_notional_quote_lots"],
    )

    maximum_notional = _quote(
        market,
        market["max_limit_order_value_quote_lots"],
    )

    mark = _price(
        market, stats["mark_price_ticks"]
    )

    requested_prices = [
        _d(request[key])
        for key in ("start_price", "end_price")
        if request.get(key) is not None
    ]

    reference = max(
        requested_prices or [mark]
    )

    if reference <= 0:
        raise ValueError("INVALID_PRICE")

    maximum_size = _floor(
        maximum_notional / reference,
        step,
    )

    maximum_price = _floor(
        maximum_notional / minimum_size,
        tick,
    )

    orders = client.active_orders(
        market["market_id"]
    )

    return {
        "symbol": market["symbol"],
        "account": account,
        "market_id": market["market_id"],

        "contract_size": _fmt(step),

        "price_increment": _fmt(tick),
        "size_increment": _fmt(step),

        "minimum_size": _fmt(minimum_size),
        "minimum_notional": _fmt(minimum_notional),
        "maximum_notional": _fmt(maximum_notional),
        "maximum_size": _fmt(maximum_size),

        "minimum_limit_price": _fmt(tick),
        "maximum_limit_price": _fmt(maximum_price),

        "maximum_size_reference_price": _fmt(
            reference
        ),

        "minimum_orders": 1,

        # Internal request limit, not a venue cap.
        "maximum_orders": MAX_LADDER_ORDERS,
        "max_open_orders": None,
        "current_open_orders": len(orders),

        "mark_price": _fmt(mark),

        "index_price": _fmt(
            _price(
                market,
                stats["oracle_price_ticks"],
            )
        ),

        "best_bid": _fmt(
            _price(
                market,
                stats["best_bid_price_ticks"],
            )
        ),

        "best_ask": _fmt(
            _price(
                market,
                stats["best_ask_price_ticks"],
            )
        ),

        "price_rounding": "nearest",
        "single_order": "midpoint",
        "allow_duplicate_prices": True,

        "maximum_batch_orders": MAX_BATCH,
        "max_leverage": market["max_leverage"],
        "network": CHAIN_NAME,
    }


def ladder_constraints(request):

    account = str(
        request["account"]
    ).lower()

    with BlinkTestClient(account) as client:
        return _constraint_snapshot(
            client, account, request
        )


def _validate_children(
    prices, sizes, constraints
):
    tick = _d(
        constraints["price_increment"]
    )

    step = _d(
        constraints["size_increment"]
    )

    min_size = _d(
        constraints["minimum_size"]
    )

    min_notional = _d(
        constraints["minimum_notional"]
    )

    max_notional = _d(
        constraints["maximum_notional"]
    )

    if not prices or len(prices) != len(sizes):
        raise ValueError(
            "BLINKTEST_INVALID_LADDER_CHILDREN"
        )

    if len(prices) > MAX_LADDER_ORDERS:
        raise ValueError(
            "BLINKTEST_LADDER_TOO_LARGE"
        )

    for price, size in zip(
        prices, sizes, strict=True
    ):
        price = _d(price)
        size = _d(size)

        if (
            price <= 0
            or size < min_size
            or price % tick != 0
            or size % step != 0
        ):
            raise ValueError(
                "BLINKTEST_INVALID_ORDER_INCREMENT"
            )

        notional = price * size

        if (
            notional < min_notional
            or notional > max_notional
        ):
            raise ValueError(
                "BLINKTEST_INVALID_ORDER_NOTIONAL"
            )


def finalize_ladder_plan(plan, request):

    routed = dict(request, exchange=name)

    tif = str(
        request.get("time_in_force") or "GTC"
    ).upper()

    if tif not in {"GTC", "GTX"}:
        raise ValueError(
            "BLINKTEST_INVALID_LADDER_TIF"
        )

    finalized = dict(plan)

    finalized["_blinktest_plan_id"] = (
        uuid.uuid4().hex
    )

    finalized["_blinktest_time_in_force"] = tif

    finalized = seal_confirmed_futures_plan(
        finalized, routed
    )

    prices, sizes = confirmed_futures_children(
        finalized,
        routed,
        finalized["instrument"],
    )

    _validate_children(
        prices,
        sizes,
        finalized["instrument"],
    )

    return finalized


def _plan_ladder(request):
    routed = dict(request, exchange=name)

    return finalize_ladder_plan(
        prepare_futures_ladder_plan(
            routed,
            ladder_constraints(routed),
        ),
        routed,
    )


def capabilities():
    # Only advertise implemented operations.
    return [
        "balance",
        "positions_orders",
        "positions_management",
        "list_instruments",
        "resolve_instrument",
        "market_price",
        "ladder",
        "cancel_orders",
        "cancel_order_group",
        "new_order",
        "market_order",
        "close_position",
        "set_tp",
        "set_sl",
    ]


def execute(request):
    operation = str(
        request.get("operation") or ""
    ).lower()

    account = str(
        request.get("account") or ""
    ).lower()

    try:

        if operation in {
            "new_order",
            "market_order",
            "close_position",
            "set_tp",
            "set_sl",
        }:

            if request.get("dry_run", False) is not False:
                raise ValueError(
                    "BLINKTEST_DRY_RUN_UNSUPPORTED"
                )

            with BlinkTestClient(account) as client:

                with _execution_lock(client):

                    if operation in {
                        "new_order", "market_order"
                    }:
                        return _execute_single(
                            client, account, operation, request
                        )

                    if operation == "close_position":
                        return _execute_close(
                            client, account, request
                        )

                    return _execute_protection(
                        client, account, operation, request
                    )

        if operation == "ladder":
            return _execute_ladder(account, request)

        if operation in {
            "cancel_orders",
            "cancel_order_group",
        }:
            with BlinkTestClient(account) as client:
                with _execution_lock(client):
                    return _execute_cancel_group(
                        client, account, operation, request
                    )

        if operation == "plan_ladder":
            return make_success(
                operation, name, account,
                data={
                    "plan": _plan_ladder(request)
                },
            )

        with BlinkTestClient(account) as client:

            if operation == "balance":
                return _balance(
                    client, account
                )

            if operation == "positions_orders":

                orders = client.active_orders()

                return make_success(
                    operation, name, account,
                    positions=_positions(client, orders),
                    open_order_count=len(orders),
                    order_groups=_groups(client, orders),
                )

            if operation == "market_price":

                requested = _requested_symbol(request)

                return make_success(
                    operation, name, account,
                    market_price=_market_price(
                        client,
                        _market(client, requested),
                        requested,
                    ),
                )

            if operation == "positions_management":
                return make_success(
                    operation, name, account,
                    positions=_positions(client),
                )

            if operation == "list_instruments":

                query = (
                    request.get("query")
                    or request.get("symbol")
                    or request.get("requested_symbol")
                )

                markets = (
                    [_market(client, query)]
                    if query
                    else client.markets()
                )

                return make_success(
                    operation, name, account,
                    data={
                        "instruments": [
                            _instrument(
                                market,
                                query or market["symbol"],
                            ).to_dict()
                            for market in markets
                            if market["status"] == "active"
                        ]
                    },
                )

            if operation == "resolve_instrument":

                requested = _requested_symbol(
                    request
                )

                return make_success(
                    operation, name, account,
                    instrument=_instrument(
                        _market(client, requested),
                        requested,
                    ),
                )

        return make_failure(
            operation, name, account,
            "NOT_IMPLEMENTED",
            "BlinkTest operation not implemented.",
        )

    except Exception as exc:

        message = str(exc)

        return make_failure(
            operation, name, account,
            "BLINKTEST_REQUEST_ERROR",
            (
                message
                if message.startswith(
                    (
                        "BLINKTEST_",
                        "INVALID_",
                        "MISSING_",
                        "CONFIRMED_",
                        "HTTP_",
                    )
                ) and len(message) < 200
                else type(exc).__name__
            ),
        )



# BLINKTEST_CANONICAL_V2

from collections import defaultdict

from ..canonical import (
    CanonicalOrderGroup,
    CanonicalMarketPrice,
)


def _order_side(row):
    side = str(row["side"]).lower()

    if side in {"bid", "buy"}:
        return "buy"

    if side in {"ask", "sell"}:
        return "sell"

    raise ValueError("BLINKTEST_UNKNOWN_ORDER_SIDE")


def _classification(row):

    kind = _order_type(row)

    if kind.startswith("takeprofit"):
        return "take_profit"

    if kind.startswith("stop"):
        return "stop_loss" if row.get(
            "reduce_only"
        ) else "trigger"

    if kind == "limit":
        return (
            "other"
            if row.get("reduce_only")
            else "entry_limit"
        )

    return "other"


def _groups(client, orders):

    markets = {
        int(m["market_id"]): m
        for m in client.markets()
    }

    grouped = defaultdict(list)

    for row in orders:

        key = (
            int(row["market_id"]),
            _order_side(row),
            _classification(row),
            bool(row.get("reduce_only")),
            _order_type(row),
        )

        grouped[key].append(row)

    result = []

    for key, items in grouped.items():

        market_id, side, classification, reducing, kind = key

        market = markets[market_id]

        quantities = [
            _size(
                market,
                row["remaining_size_base_lots"],
            )
            for row in items
        ]

        prices = [
            (
                _price(market, row["price_ticks"])
                if row.get("price_ticks") is not None
                else None
            )
            for row in items
        ]

        triggers = [
            (
                _price(
                    market,
                    row["trigger_price_ticks"],
                )
                if row.get("trigger_price_ticks")
                is not None
                else None
            )
            for row in items
        ]

        total = sum(quantities, Decimal(0))

        valid_prices = [
            price for price in prices
            if price is not None and price > 0
        ]

        valid_triggers = [
            price for price in triggers
            if price is not None and price > 0
        ]

        vwap = None

        if (
            total > 0
            and len(valid_prices) == len(items)
        ):
            vwap = _fmt(
                sum(
                    (
                        price * quantity
                        for price, quantity in zip(
                            prices, quantities
                        )
                    ),
                    Decimal(0),
                ) / total
            )

        common_price = (
            _fmt(valid_prices[0])
            if valid_prices
            and len(valid_prices) == len(items)
            and len(set(valid_prices)) == 1
            else None
        )

        common_trigger = (
            _fmt(valid_triggers[0])
            if valid_triggers
            and len(valid_triggers) == len(items)
            and len(set(valid_triggers)) == 1
            else None
        )

        # Cancellation uses client order IDs.
        ids = [
            str(row["client_order_id"])
            for row in items
            if row.get("client_order_id") is not None
        ]

        result.append(
            CanonicalOrderGroup(
                symbol=market["symbol"].upper(),
                side=side,
                exchange_instrument=market["symbol"],
                order_count=len(items),
                total_size=_fmt(total),
                vwap=vwap,
                min_price=(
                    _fmt(min(valid_prices))
                    if valid_prices else None
                ),
                max_price=(
                    _fmt(max(valid_prices))
                    if valid_prices else None
                ),
                classification=classification,
                display_type=(
                    "TP"
                    if classification == "take_profit"
                    else "SL"
                    if classification == "stop_loss"
                    else kind.upper()
                ),
                reduce_only=reducing,
                trigger_price=common_trigger,
                limit_price=common_price,
                order_ids=(
                    ids
                    if len(ids) == len(items)
                    else None
                ),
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


def _market_price(client, market, requested):

    stats = _stats(client, market)

    instrument = _instrument(
        market, requested
    ).to_dict()

    def convert_price(key):
        value = stats.get(key)

        return (
            _fmt(_price(market, value))
            if value is not None
            else None
        )

    return CanonicalMarketPrice(
        market=market["symbol"],

        **instrument,

        mark_price=convert_price(
            "mark_price_ticks"
        ),

        oracle_price=convert_price(
            "oracle_price_ticks"
        ),

        price=convert_price(
            "last_price_ticks"
        ),

        volume_24h_base=(
            _fmt(
                _size(
                    market,
                    stats["volume_24h_base_lots"],
                )
            )
            if stats.get("volume_24h_base_lots")
            is not None
            else None
        ),

        volume_24h_quote=(
            _fmt(
                _quote(
                    market,
                    stats["volume_24h_quote_lots"],
                )
            )
            if stats.get("volume_24h_quote_lots")
            is not None
            else None
        ),

        change_24h_pct=(
            _fmt(_d(stats["change_24h_bps"]) / 100)
            if stats.get("change_24h_bps")
            is not None
            else None
        ),
    )



# BLINKTEST_NATIVE_WRITES_V1

WRITE_CALLS = {
    "place_order": "place_orders",
    "place_multiple_orders": "place_orders",
    "cancel_order": "cancel_orders",
    "place_oco_order": "place_orders",
}


def _verify_delegation(client, permission):

    state = _account_state(client)

    matches = [
        row for row in state.get("delegations", [])
        if row.get("delegate") == client.delegate
    ]

    if len(matches) != 1:
        raise ValueError(
            "BLINKTEST_DELEGATION_NOT_FOUND"
        )

    delegation = matches[0]

    if permission not in delegation.get(
        "permissions", []
    ):
        raise ValueError(
            "BLINKTEST_PERMISSION_MISSING"
        )

    expiry = delegation.get("expires_at_ns")

    if expiry and int(expiry) <= time.time_ns():
        raise ValueError(
            "BLINKTEST_DELEGATION_EXPIRED"
        )


def _submit_perps(client, call_name, payload):

    if call_name not in WRITE_CALLS:
        raise ValueError(
            "BLINKTEST_UNSUPPORTED_WRITE_CALL"
        )

    if (
        payload.get("owner") != client.owner
        or payload.get("subaccount_id")
        != client.subaccount_id
        or payload.get("vault_id") is not None
    ):
        raise ValueError(
            "BLINKTEST_ACCOUNT_SCOPE_MISMATCH"
        )

    if call_name == "place_multiple_orders":

        if not 1 <= len(payload["orders"]) <= MAX_BATCH:
            raise ValueError(
                "BLINKTEST_INVALID_BATCH_SIZE"
            )

    _verify_delegation(
        client, WRITE_CALLS[call_name]
    )

    if payload.get("reduce_only") is True:
        _verify_delegation(
            client, "decrease_position"
        )

    # Always validate the live target network and schema.
    serializer = client.load_schema()

    generation = max(
        time.time_ns() // 1_000_000,
        getattr(client, "_last_generation", 0) + 1,
    )

    client._last_generation = generation

    body = serializer.build_signed_transaction(
        {
            "perps": {
                call_name: payload
            }
        },
        client.signer,
        generation=generation,
    )

    try:
        response = client.session.post(
            f"{SEQUENCER}/sequencer/txs",
            json=body,
            timeout=TIMEOUT,
            allow_redirects=False,
        )

    except requests.RequestException as exc:

        # Never blindly retry an ambiguous submission.
        raise BlinkTestAPIError(
            "BLINKTEST_SUBMISSION_UNCERTAIN"
        ) from exc

    if not response.ok:

        error_code = None

        try:
            error_code = response.json().get(
                "details", {}
            ).get("error_code")
        except Exception:
            pass

        safe_code = (
            str(error_code)
            if error_code
            and re.fullmatch(
                r"[a-zA-Z0-9_]+",
                str(error_code),
            )
            else "unknown"
        )

        raise BlinkTestAPIError(
            f"BLINKTEST_TX_HTTP_{response.status_code}"
            f":{safe_code}"
        )

    try:
        receipt = response.json()
    except Exception as exc:
        raise BlinkTestAPIError(
            "BLINKTEST_RECEIPT_UNCERTAIN"
        ) from exc

    return receipt


def _lookup_order(client, market_id, client_id):

    try:
        result = client.account_get(
            "orders",
            {
                "market_type": "perp",
                "market_id": market_id,
                "status": "all",
                "client_order_id": str(client_id),
            },
        )

    except BlinkTestAPIError as exc:

        if str(exc) == "HTTP_404":
            return None

        raise

    rows = result.get("orders", [])

    if isinstance(result.get("order"), dict):
        rows = [result["order"]]

    matches = [
        row for row in rows
        if str(row.get("client_order_id"))
        == str(client_id)
    ]

    if not matches:
        return None

    if len(matches) != 1:
        raise BlinkTestAPIError(
            "BLINKTEST_ORDER_LOOKUP_AMBIGUOUS"
        )

    return matches[0]


def _wait_for_order(
    client, market_id, client_id, timeout=15
):

    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:

        row = _lookup_order(
            client, market_id, client_id
        )

        if row is not None:
            return row

        time.sleep(0.5)

    return None


def _cancel_client_order(client, client_id):

    return _submit_perps(
        client,
        "cancel_order",
        {
            "owner": client.owner,
            "vault_id": None,
            "subaccount_id": client.subaccount_id,
            "client_order_id": int(client_id),
        },
    )



# BLINKTEST_LADDER_EXECUTION_V1

import hashlib
import json
import fcntl
import os

from contextlib import contextmanager

from paths import (
    journal_path,
    open_private_lock,
    atomic_write_text,
)

from ..canonical import (
    CanonicalLadderResult,
    CanonicalCancelGroupResult,
)

from ..ladder_progress import emit_progress


def _account_scope(client):

    return hashlib.sha256(
        (
            client.owner
            + ":"
            + str(client.subaccount_id)
        ).encode()
    ).hexdigest()


@contextmanager
def _execution_lock(client):

    fd = open_private_lock(
        journal_path(
            name,
            _account_scope(client) + "-account.lock",
        )
    )

    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _save_journal(path, record):

    atomic_write_text(
        path,
        json.dumps(
            record,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ),
    )


def _client_id(digest, index):

    raw = hashlib.sha256(
        f"{digest}:{index}".encode()
    ).digest()

    return (
        int.from_bytes(raw[:8], "little")
        & 0x7FFFFFFFFFFFFFFF
    ) or 1


def _wire_ladder_children(
    market, prices, sizes, side, digest, tif
):

    fill_method = {
        "GTC": "Gtc",
        "GTX": "PostOnly",
    }[tif]

    children = []

    for i, (price, size) in enumerate(
        zip(prices, sizes, strict=True)
    ):

        ticks = _d(price) / _tick(market)
        lots = _d(size) / _step(market)

        if (
            ticks != ticks.to_integral_value()
            or lots != lots.to_integral_value()
        ):
            raise ValueError(
                "BLINKTEST_INVALID_WIRE_INCREMENT"
            )

        children.append({
            "market_id": int(market["market_id"]),
            "side": "Bid" if side == "buy" else "Ask",
            "order_type": "Limit",
            "order_fill_method": fill_method,
            "price": int(ticks),
            "quantity": int(lots),
            "client_order_id": _client_id(digest, i),
            "offset": None,
            "max_price": None,
            "trigger_price": None,
            "parent": None,
            "sibling": None,
        })

    ids = {
        child["client_order_id"]
        for child in children
    }

    if len(ids) != len(children):
        raise ValueError(
            "BLINKTEST_DUPLICATE_CLIENT_ID"
        )

    return children


def _matches_child(row, child):

    if row is None:
        return False

    return (
        str(row.get("client_order_id"))
        == str(child["client_order_id"])

        and int(row["market_id"])
        == child["market_id"]

        and int(row["price_ticks"])
        == child["price"]

        and int(row["original_size_base_lots"])
        == child["quantity"]

        and _order_side(row) == (
            "buy" if child["side"] == "Bid"
            else "sell"
        )

        and _order_type(row) == "limit"

        and row.get("reduce_only") is not True
    )


def _emit_ladder_progress(
    callback, reports, total, status
):

    try:
        emit_progress(
            callback,
            status=status,
            placed=sum(
                r["status"] in {
                    "accepted", "filled"
                }
                for r in reports
            ),
            total=total,
        )
    except Exception:
        pass


def _reconcile_ladder(
    client, children, reports
):

    for attempt in range(3):

        try:
            active = {
                str(row["client_order_id"]): row
                for row in client.active_orders()
                if row.get("client_order_id")
                is not None
            }

        except Exception:
            active = {}

        for index, child in enumerate(children):

            report = reports[index]

            if report["status"] != "unknown":
                continue

            cid = str(child["client_order_id"])

            try:

                row = active.get(cid)

                if row is None:
                    row = _lookup_order(
                        client,
                        child["market_id"],
                        cid,
                    )

                if row is None:
                    continue

                if not _matches_child(row, child):
                    report["error"] = (
                        "order_identity_mismatch"
                    )
                    continue

                status = row["status"]

                if status == "active":
                    report["status"] = "accepted"

                elif status == "placed":
                    report["status"] = "filled"

                elif status in {
                    "canceled", "expired"
                }:
                    report["status"] = "rejected"
                    report["error"] = (
                        "order_no_longer_active"
                    )

                else:
                    continue

                report["order_id"] = cid
                report["exchange_order_id"] = str(
                    row["order_id"]
                )

            except Exception:
                continue

        if not any(
            report["status"] == "unknown"
            for report in reports
        ):
            break

        if attempt < 2:
            time.sleep(0.7)


def _execute_ladder(account, request):

    if request.get("dry_run", False) is not False:
        raise ValueError(
            "BLINKTEST_DRY_RUN_UNSUPPORTED"
        )

    plan = request.get("confirmed_plan")

    if not isinstance(plan, dict):
        raise ValueError(
            "CONFIRMED_LADDER_PLAN_REQUIRED"
        )

    routed = dict(request, exchange=name)
    snapshot = plan["instrument"]

    prices, sizes = confirmed_futures_children(
        plan, routed, snapshot
    )

    if snapshot.get("account") != account:
        raise ValueError(
            "BLINKTEST_CONFIRMED_ACCOUNT_MISMATCH"
        )

    digest = str(plan["_confirmation_digest"])

    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError(
            "BLINKTEST_INVALID_CONFIRMATION_DIGEST"
        )

    side = str(request["side"]).lower()

    if side not in {"buy", "sell"}:
        raise ValueError("INVALID_SIDE")

    tif = str(
        plan.get("_blinktest_time_in_force") or "GTC"
    ).upper()

    if tif not in {"GTC", "GTX"} or tif != str(
        request.get("time_in_force") or "GTC"
    ).upper():
        raise ValueError(
            "BLINKTEST_TIME_IN_FORCE_MISMATCH"
        )

    with BlinkTestClient(account) as client:

        with _execution_lock(client):

            scope = _account_scope(client)

            journal = journal_path(
                name,
                scope + "-" + digest + ".json",
            )

            if journal.exists():
                raise ValueError(
                    "BLINKTEST_CONFIRMATION_ALREADY_EXECUTED"
                )

            fresh = _constraint_snapshot(
                client, account, request
            )

            for field in (
                "symbol",
                "account",
                "market_id",
                "contract_size",
                "price_increment",
                "size_increment",
            ):

                if str(snapshot.get(field)) != str(
                    fresh.get(field)
                ):
                    raise ValueError(
                        "BLINKTEST_CONFIRMED_INSTRUMENT_CHANGED"
                    )

            _validate_children(
                prices, sizes, fresh
            )

            market = _market(
                client, fresh["symbol"]
            )

            children = _wire_ladder_children(
                market,
                prices,
                sizes,
                side,
                digest,
                tif,
            )

            existing_ids = {
                str(row["client_order_id"])
                for row in client.active_orders()
                if row.get("client_order_id")
                is not None
            }

            if any(
                str(child["client_order_id"])
                in existing_ids
                for child in children
            ):
                raise ValueError(
                    "BLINKTEST_CLIENT_ID_ALREADY_ACTIVE"
                )

            reports = [
                {
                    "client_order_id": str(
                        child["client_order_id"]
                    ),
                    "status": "unsubmitted",
                }
                for child in children
            ]

            record = {
                "exchange": name,
                "account": account,
                "operation": "ladder",
                "confirmation_digest": digest,
                "state": "pending",
                "created_at": int(time.time()),
                "children": children,
                "reports": reports,
            }

            _save_journal(journal, record)

            batch_count = 0

            for offset in range(
                0, len(children), MAX_BATCH
            ):

                batch = children[
                    offset:offset + MAX_BATCH
                ]

                batch_reports = reports[
                    offset:offset + len(batch)
                ]

                # Persist the uncertain state before sending.
                for report in batch_reports:
                    report["status"] = "unknown"

                _save_journal(journal, record)

                batch_count += 1

                try:

                    receipt = _submit_perps(
                        client,
                        "place_multiple_orders",
                        {
                            "owner": client.owner,
                            "vault_id": None,
                            "subaccount_id":
                                client.subaccount_id,
                            "orders": batch,
                        },
                    )

                    tx_id = receipt.get("id")

                    if not tx_id:
                        raise BlinkTestAPIError(
                            "BLINKTEST_RECEIPT_UNCERTAIN"
                        )

                    for report in batch_reports:
                        report["transaction_id"] = tx_id

                    _save_journal(journal, record)

                    _emit_ladder_progress(
                        request.get("on_progress"),
                        reports,
                        len(children),
                        "submitting",
                    )

                except Exception as exc:

                    reason = (
                        str(exc)
                        if isinstance(
                            exc, BlinkTestAPIError
                        )
                        else type(exc).__name__
                    )

                    for report in batch_reports:
                        report["error"] = reason

                    _save_journal(journal, record)

                    # Stop after an ambiguous or rejected batch.
                    # Never automatically resubmit.
                    break

            _emit_ladder_progress(
                request.get("on_progress"),
                reports,
                len(children),
                "reconciling",
            )

            # Reconcile after all submission attempts.
            _reconcile_ladder(
                client, children, reports
            )

            accepted = [
                i for i, report in enumerate(reports)
                if report["status"] in {
                    "accepted", "filled"
                }
            ]

            unknown = sum(
                r["status"] == "unknown"
                for r in reports
            )

            rejected = sum(
                r["status"] == "rejected"
                for r in reports
            )

            skipped = sum(
                r["status"] == "unsubmitted"
                for r in reports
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
                        (_d(sizes[i]) for i in accepted),
                        Decimal(0),
                    )
                ),

                batch_count=batch_count,

                verified=verified,

                partial=(
                    not verified
                    and bool(accepted or unknown)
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
                    reports[i]["order_id"]
                    for i in accepted
                ],

                batches=reports,

                rate_limited=any(
                    "HTTP_429" in str(r.get("error", ""))
                    for r in reports
                ),
            )

            record["state"] = (
                "unresolved" if unknown else "resolved"
            )

            record["result"] = result.to_dict()

            _save_journal(journal, record)

            _emit_ladder_progress(
                request.get("on_progress"),
                reports,
                len(children),
                "complete" if verified else "incomplete",
            )

            if verified:
                return make_success(
                    "ladder", name, account,
                    ladder=result,
                )

            native_errors = list(dict.fromkeys(
                str(report.get("error"))
                for report in reports
                if report.get("error")
                and re.fullmatch(
                    r"BLINKTEST_TX_HTTP_[0-9]{3}:[a-zA-Z0-9_]+",
                    str(report["error"]),
                )
            ))

            exchange_reason = (
                "; ".join(native_errors)
                if native_errors else None
            )

            message = (
                f"Exchange error: {exchange_reason}. "
                "Review individual receipts before retrying."
                if exchange_reason
                else "Review individual receipts before retrying."
            )

            return make_failure(
                "ladder", name, account,
                "BLINKTEST_LADDER_INCOMPLETE",
                message,
                ladder=result,
                exchange_reason=exchange_reason,
            )


def _cancel_matches(row, market_id, side, kind):

    if int(row["market_id"]) != market_id:
        return False

    if side != "all" and _order_side(row) != side:
        return False

    classification = _classification(row)

    if kind == "all":
        return True

    if kind in {"tp", "take_profit", "take_profit_market"}:
        return classification == "take_profit"

    if kind in {"sl", "stop_loss", "stop_market"}:
        return classification == "stop_loss"

    if kind in {"entry_limit", "trigger", "other"}:
        return classification == kind

    if kind in {"limit", "market"}:
        return _order_type(row) == kind

    return False


def _execute_cancel_group(
    client, account, operation, request
):

    if request.get("dry_run", False) is not False:
        raise ValueError(
            "BLINKTEST_DRY_RUN_UNSUPPORTED"
        )

    market = _market(
        client, _requested_symbol(request)
    )

    market_id = int(market["market_id"])

    side = str(request.get("side") or "").lower()
    kind = str(request.get("order_type") or "").lower()

    allowed_kinds = {
        "all", "tp", "sl",
        "take_profit", "stop_loss",
        "take_profit_market", "stop_market",
        "entry_limit", "trigger", "other",
        "limit", "market",
    }

    if (
        side not in {"buy", "sell", "all"}
        or kind not in allowed_kinds
    ):
        raise ValueError(
            "BLINKTEST_EXACT_CANCEL_SCOPE_REQUIRED"
        )

    active = {}

    for row in client.active_orders():

        cid = row.get("client_order_id")

        if cid is None:

            if _cancel_matches(
                row, market_id, side, kind
            ):
                raise ValueError(
                    "BLINKTEST_MISSING_CANCEL_CLIENT_ID"
                )

            continue

        cid = str(cid)

        if cid in active:
            raise ValueError(
                "BLINKTEST_DUPLICATE_ACTIVE_CLIENT_ID"
            )

        active[cid] = row

    matching = {
        cid: row
        for cid, row in active.items()
        if _cancel_matches(
            row, market_id, side, kind
        )
    }

    selected = request.get("order_ids")

    if selected is None:
        ids = list(matching)

    else:

        if not isinstance(selected, (list, tuple)):
            raise ValueError(
                "BLINKTEST_INVALID_CANCEL_IDS"
            )

        ids = list(dict.fromkeys(
            str(value) for value in selected
        ))

        for cid in ids:

            if not re.fullmatch(r"[0-9]+", cid):
                raise ValueError(
                    "BLINKTEST_INVALID_CANCEL_ID"
                )

            if not 0 <= int(cid) < 2**64:
                raise ValueError(
                    "BLINKTEST_INVALID_CANCEL_ID"
                )

            if cid in active and cid not in matching:
                raise ValueError(
                    "BLINKTEST_CANCEL_SCOPE_MISMATCH"
                )

    journal = journal_path(
        name,
        _account_scope(client)
        + "-cancel-"
        + uuid.uuid4().hex
        + ".json",
    )

    receipts = []

    record = {
        "exchange": name,
        "account": account,
        "operation": operation,
        "state": "pending",
        "created_at": int(time.time()),
        "target_ids": ids,
        "receipts": receipts,
    }

    _save_journal(journal, record)

    stop = False

    for cid in ids:

        if cid not in matching:
            receipts.append({
                "order_id": cid,
                "status": "already_absent",
            })
            continue

        if stop:
            receipts.append({
                "order_id": cid,
                "status": "unsubmitted",
            })
            continue

        report = {
            "order_id": cid,
            "status": "unknown",
        }

        receipts.append(report)

        _save_journal(journal, record)

        try:

            receipt = _cancel_client_order(
                client, cid
            )

            tx_id = receipt.get("id")

            if not tx_id:
                raise BlinkTestAPIError(
                    "BLINKTEST_RECEIPT_UNCERTAIN"
                )

            report["status"] = "acknowledged"
            report["transaction_id"] = tx_id

        except Exception as exc:

            report["error"] = (
                str(exc)
                if isinstance(exc, BlinkTestAPIError)
                else type(exc).__name__
            )

            if (
                "UNCERTAIN" in report["error"]
                or "HTTP_429" in report["error"]
                or "HTTP_5" in report["error"]
            ):
                stop = True

        _save_journal(journal, record)

    remaining = set(ids)
    verified_snapshot = False

    for attempt in range(3):

        try:

            live_ids = {
                str(row["client_order_id"])
                for row in client.active_orders()
                if row.get("client_order_id")
                is not None
            }

            remaining = set(ids) & live_ids
            verified_snapshot = True

            if not remaining:
                break

        except Exception:
            verified_snapshot = False

        time.sleep(0.6)

    absent = (
        len(ids) - len(remaining)
        if verified_snapshot else 0
    )

    verified = (
        verified_snapshot and not remaining
    )

    acknowledged = sum(
        row["status"] == "acknowledged"
        for row in receipts
    )

    result = CanonicalCancelGroupResult(
        symbol=str(request["symbol"]),
        side=side,

        targeted_order_count=len(ids),
        cancelled_order_count=acknowledged,
        confirmed_absent_count=absent,
        remaining_target_count=len(ids) - absent,

        verified=verified,

        partial=not verified and absent > 0,

        status=(
            "success" if verified
            else "partial" if absent else "unknown"
        ),

        batch_count=acknowledged,
        batches=receipts,

        requested_cancel_count=len(ids),
        verified_cancel_count=absent,

        rate_limited=any(
            "HTTP_429" in str(r.get("error", ""))
            for r in receipts
        ),
    )

    record["state"] = (
        "resolved" if verified else "unresolved"
    )

    record["result"] = result.to_dict()

    _save_journal(journal, record)

    if verified:

        return make_success(
            operation, name, account,
            cancel_group=result,
        )

    return make_failure(
        operation, name, account,
        "BLINKTEST_CANCEL_INCOMPLETE",
        "Some cancellations remain unverified.",
        cancel_group=result,
    )



# BLINKTEST_POSITION_EXECUTION_V1

from ..canonical import (
    CanonicalOrderResult,
    CanonicalPositionActionResult,
)


def _boolean(value):

    if isinstance(value, bool):
        return value

    value = str(value).strip().lower()

    if value in {"true", "1", "yes"}:
        return True

    if value in {"false", "0", "no", "none", ""}:
        return False

    raise ValueError("BLINKTEST_INVALID_BOOLEAN")


def _position_direction(value):

    value = str(value or "").lower()

    if value in {"long", "buy"}:
        return "long"

    if value in {"short", "sell"}:
        return "short"

    raise ValueError(
        "BLINKTEST_POSITION_DIRECTION_REQUIRED"
    )


def _target_position(client, market, direction):

    rows = client.account_get(
        "positions"
    )["positions"]

    matches = [
        row for row in rows
        if int(row["market_id"])
        == int(market["market_id"])
        and int(row["size_base_lots"]) != 0
        and _position_side(row) == direction
    ]

    if len(matches) > 1:
        raise ValueError(
            "BLINKTEST_AMBIGUOUS_POSITION"
        )

    return matches[0] if matches else None


def _wire_integer(value, increment):

    value = _d(value)
    increment = _d(increment)

    if (
        not value.is_finite()
        or value <= 0
        or increment <= 0
    ):
        raise ValueError(
            "BLINKTEST_INVALID_ORDER_VALUE"
        )

    wire = value / increment

    if wire != wire.to_integral_value():
        raise ValueError(
            "BLINKTEST_INVALID_ORDER_INCREMENT"
        )

    return int(wire)


def _new_client_id():

    return (
        uuid.uuid4().int
        & 0x7FFFFFFFFFFFFFFF
    ) or 1


def _order_payload(
    client,
    market,
    side,
    kind,
    quantity,
    price=None,
    trigger=None,
    reduce_only=False,
    tif="Gtc",
):

    return {
        "owner": client.owner,
        "vault_id": None,
        "subaccount_id": client.subaccount_id,
        "market_id": int(market["market_id"]),
        "side": "Bid" if side == "buy" else "Ask",
        "order_type": kind,
        "order_fill_method": tif,
        "quantity": quantity,
        "price": price,
        "client_order_id": _new_client_id(),
        "offset": None,
        "max_price": None,
        "trigger_price": trigger,
        "parent": None,
        "reduce_only": reduce_only,
    }



# BLINKTEST_RECEIPT_IDENTITY_V2

def _receipt_identity_matches(row, payload):

    cid = str(payload["client_order_id"])

    completed_market = (
        payload["order_type"] == "Market"
        and _order_type(row) == "market"
        and row.get("status") == "placed"
        and int(row["remaining_size_base_lots"]) == 0
    )

    # Historical completed market orders may omit
    # reduce_only. Active orders must report it.
    if "reduce_only" in row:
        reduce_matches = (
            isinstance(row["reduce_only"], bool)
            and row["reduce_only"] == payload["reduce_only"]
        )
    else:
        reduce_matches = completed_market

    matches = (
        str(row["client_order_id"]) == cid
        and int(row["market_id"]) == payload["market_id"]
        and row.get("market_type") == "perp"
        and int(row["original_size_base_lots"])
        == payload["quantity"]
        and _order_side(row) == (
            "buy" if payload["side"] == "Bid"
            else "sell"
        )
        and _order_type(row) == re.sub(
            r"[^a-z]",
            "",
            payload["order_type"].lower(),
        )
        and reduce_matches
    )

    if payload["order_type"] == "Market":
        matches = matches and completed_market

    if payload["price"] is not None:

        matches = matches and (
            int(row["price_ticks"]) == payload["price"]
        )

    if payload["trigger_price"] is not None:

        matches = matches and (
            int(row["trigger_price_ticks"])
            == payload["trigger_price"]
        )

    return matches


def _submit_and_verify_order(
    client, payload, operation
):

    cid = str(payload["client_order_id"])
    market_id = payload["market_id"]

    if _lookup_order(client, market_id, cid):
        raise ValueError(
            "BLINKTEST_CLIENT_ID_ALREADY_EXISTS"
        )

    path = journal_path(
        name,
        _account_scope(client)
        + "-"
        + operation
        + "-"
        + cid
        + ".json",
    )

    record = {
        "exchange": name,
        "account": client.account,
        "operation": operation,
        "state": "pending",
        "created_at": int(time.time()),
        "order": payload,
    }

    _save_journal(path, record)

    report = {
        "client_order_id": cid,
        "status": "unknown",
        "verified": False,
    }

    try:

        receipt = _submit_perps(
            client,
            "place_order",
            payload,
        )

        report["transaction_id"] = receipt.get("id")

    except Exception as exc:

        report["error"] = (
            str(exc)
            if isinstance(exc, BlinkTestAPIError)
            else type(exc).__name__
        )

    record["report"] = report
    _save_journal(path, record)

    row = None

    try:

        row = _wait_for_order(
            client, market_id, cid
        )

        if row:

            matches = _receipt_identity_matches(row, payload)

            if matches:

                status = row["status"]

                allowed = (
                    {"placed"}
                    if payload["order_type"] == "Market"
                    else {"active"}
                    if payload["trigger_price"] is not None
                    else {"active", "placed"}
                )

                if status in allowed:
                    report["verified"] = True
                    report["status"] = (
                        "filled" if status == "placed"
                        else "accepted"
                    )

                elif status in {"canceled", "expired"}:
                    report["status"] = "rejected"

                report["exchange_order_id"] = str(
                    row["order_id"]
                )

            else:
                report["error"] = (
                    "order_identity_mismatch"
                )

    except Exception as exc:

        report["verification_error"] = (
            type(exc).__name__
        )

    record["report"] = report

    record["state"] = (
        "resolved"
        if report["status"] != "unknown"
        else "unresolved"
    )

    _save_journal(path, record)

    return report


def _execute_single(
    client, account, operation, request
):

    market = _market(
        client, _requested_symbol(request)
    )

    if market["status"] != "active":
        raise ValueError(
            "BLINKTEST_MARKET_DISABLED"
        )

    side = str(request.get("side") or "").lower()

    if side not in {"buy", "sell"}:
        raise ValueError("INVALID_SIDE")

    kind = str(
        request.get("order_type")
        or request.get("type")
        or "limit"
    ).lower()

    if operation == "market_order":
        kind = "market"

    if kind not in {"limit", "market"}:
        raise ValueError(
            "BLINKTEST_UNSUPPORTED_ORDER_TYPE"
        )

    volume = _d(
        request.get("volume")
        or request.get("size")
        or request.get("quantity")
        or "0"
    )

    qty = _wire_integer(
        volume, _step(market)
    )

    if qty < int(
        market["min_size_base_lots"]
    ):
        raise ValueError(
            "BLINKTEST_BELOW_MINIMUM_SIZE"
        )

    reducing = _boolean(
        request.get(
            "reduce_only",
            request.get("reduceOnly", False),
        )
    )

    if reducing:

        direction = (
            "long" if side == "sell"
            else "short"
        )

        position = _target_position(
            client, market, direction
        )

        if (
            position is None
            or qty > abs(
                int(position["size_base_lots"])
            )
        ):
            raise ValueError(
                "BLINKTEST_INVALID_REDUCE_ONLY_SIZE"
            )

    tif = str(
        request.get("time_in_force") or "GTC"
    ).upper()

    mapping = {
        "GTC": "Gtc",
        "GTX": "PostOnly",
        "IOC": "Ioc",
        "FOK": "Fok",
    }

    if tif not in mapping:
        raise ValueError(
            "BLINKTEST_INVALID_TIF"
        )

    stats = _stats(client, market)

    if kind == "market":

        if tif != "GTC":
            raise ValueError(
                "BLINKTEST_MARKET_REQUIRES_GTC"
            )

        price = Decimal(0)
        wire_price = None

        reference = _price(
            market,
            stats[
                "best_ask_price_ticks"
                if side == "buy"
                else "best_bid_price_ticks"
            ],
        )

        maximum = _quote(
            market,
            market["max_market_order_value_quote_lots"],
        )

    else:

        price = _d(request["price"])

        wire_price = _wire_integer(
            price, _tick(market)
        )

        reference = price

        maximum = _quote(
            market,
            market["max_limit_order_value_quote_lots"],
        )

    minimum = _quote(
        market,
        market["min_order_notional_quote_lots"],
    )

    if not minimum <= reference * volume <= maximum:
        raise ValueError(
            "BLINKTEST_INVALID_ORDER_NOTIONAL"
        )

    payload = _order_payload(
        client,
        market,
        side,
        kind.capitalize(),
        qty,
        price=wire_price,
        reduce_only=reducing,
        tif=mapping[tif],
    )

    report = _submit_and_verify_order(
        client, payload, operation
    )

    verified = report["verified"]

    result = CanonicalOrderResult(
        symbol=str(request["symbol"]),
        side=side,
        order_type=kind,

        requested_volume=_fmt(volume),
        requested_price=_fmt(price),

        submitted_volume=(
            _fmt(volume) if verified else "0"
        ),

        submitted_price=_fmt(price),

        verified=verified,
        status=report["status"],

        exchange_order_id=report.get(
            "exchange_order_id"
        ),

        client_order_id=report["client_order_id"],
    )

    if verified:

        return make_success(
            operation,
            name,
            account,
            order=result,
            data={"receipt": report},
        )

    return make_failure(
        operation, name, account,
        "BLINKTEST_ORDER_UNVERIFIED",
        "Review the order receipt before retrying.",
        order=result,
        data={"receipt": report},
    )


def _execute_close(client, account, request):

    market = _market(
        client, _requested_symbol(request)
    )

    direction = _position_direction(
        request.get("side")
    )

    position = _target_position(
        client, market, direction
    )

    if position is None:
        raise ValueError(
            "BLINKTEST_POSITION_NOT_FOUND"
        )

    qty = abs(
        int(position["size_base_lots"])
    )

    current = _size(market, qty)

    expected = request.get(
        "expected_position_size"
    )

    if (
        expected is not None
        and _d(expected) != current
    ):
        raise ValueError(
            "BLINKTEST_POSITION_SIZE_CHANGED"
        )

    payload = _order_payload(
        client,
        market,
        "sell" if direction == "long" else "buy",
        "Market",
        qty,
        reduce_only=True,
    )

    report = _submit_and_verify_order(
        client, payload, "close_position"
    )

    remaining = None

    for _ in range(10):

        row = _target_position(
            client, market, direction
        )

        remaining = (
            _size(
                market,
                abs(int(row["size_base_lots"])),
            )
            if row else Decimal(0)
        )

        if remaining == 0:
            break

        time.sleep(0.5)

    verified = (
        remaining == 0
        and report.get("verified") is True
        and report.get("status") == "filled"
    )

    result = CanonicalPositionActionResult(
        operation="close_position",
        symbol=str(request["symbol"]),
        verified=verified,
        status=(
            "success" if verified
            else "partial" if 0 < remaining < current
            else "unknown"
        ),
        current_side=direction,
        current_size=_fmt(remaining),
    )

    if verified:

        return make_success(
            "close_position",
            name,
            account,
            position_action=result,
            data={"receipt": report},
        )

    return make_failure(
        "close_position", name, account,
        "BLINKTEST_CLOSE_INCOMPLETE",
        "Review position and transaction receipt before retrying.",
        position_action=result,
        data={"receipt": report},
    )


def _protection_rows(
    client, market, direction, classification
):

    closing_side = (
        "sell" if direction == "long" else "buy"
    )

    return [
        row for row in client.active_orders(
            market["market_id"]
        )
        if row.get("reduce_only") is True
        and _order_side(row) == closing_side
        and _classification(row) == classification
    ]


def _execute_protection(
    client, account, operation, request
):

    market = _market(
        client, _requested_symbol(request)
    )

    direction = _position_direction(
        request.get("side")
    )

    side = (
        "sell" if direction == "long" else "buy"
    )

    price = _d(request["price"])

    if not price.is_finite() or price < 0:
        raise ValueError(
            "BLINKTEST_INVALID_PROTECTION_PRICE"
        )

    is_tp = operation == "set_tp"

    classification = (
        "take_profit" if is_tp else "stop_loss"
    )

    native_kind = (
        "TakeProfitMarket" if is_tp else "StopMarket"
    )

    position = _target_position(
        client, market, direction
    )

    old = _protection_rows(
        client, market, direction, classification
    )

    qty = None
    trigger = None

    # Validate positive replacement before removing anything.
    if price > 0:

        if position is None:
            raise ValueError(
                "BLINKTEST_POSITION_NOT_FOUND"
            )

        qty = abs(
            int(position["size_base_lots"])
        )

        trigger = _wire_integer(
            price, _tick(market)
        )

        mark = _price(
            market,
            _stats(client, market)["mark_price_ticks"],
        )

        above = (
            (direction == "long" and is_tp)
            or (direction == "short" and not is_tp)
        )

        if (
            (above and price <= mark)
            or (not above and price >= mark)
        ):
            raise ValueError(
                "BLINKTEST_INVALID_TRIGGER_DIRECTION"
            )

        if (
            len(old) == 1
            and old[0].get("trigger_price_ticks")
            is not None
            and int(old[0]["trigger_price_ticks"])
            == trigger
            and int(old[0]["remaining_size_base_lots"])
            == qty
            and _order_type(old[0])
            == _order_type({"order_type": native_kind})
        ):

            result = CanonicalPositionActionResult(
                operation=operation,
                symbol=str(request["symbol"]),
                verified=True,
                price=_fmt(price),
                removed=False,
                current_side=direction,
                exchange_order_id=str(old[0]["order_id"]),
            )

            return make_success(
                operation, name, account,
                position_action=result,
            )

    if old:

        if any(
            row.get("client_order_id") is None
            for row in old
        ):
            raise ValueError(
                "BLINKTEST_MISSING_PROTECTION_CLIENT_ID"
            )

        cancellation = _execute_cancel_group(
            client,
            account,
            "cancel_order_group",
            {
                "symbol": str(request["symbol"]),
                "side": side,
                "order_type": classification,
                "order_ids": [
                    str(row["client_order_id"])
                    for row in old
                ],
            },
        )

        if not cancellation.success:

            return make_failure(
                operation, name, account,
                "BLINKTEST_PROTECTION_CANCEL_UNVERIFIED",
                "Existing protection cancellation is unverified.",
                position_action=CanonicalPositionActionResult(
                    operation=operation,
                    symbol=str(request["symbol"]),
                    verified=False,
                    price=_fmt(price),
                    removed=False,
                    status="unknown",
                    current_side=direction,
                ),
            )

    if price == 0:

        verified = not _protection_rows(
            client,
            market,
            direction,
            classification,
        )

        report = {}

    else:

        # Position may have changed during cancellation.
        fresh = _target_position(
            client, market, direction
        )

        if (
            fresh is None
            or abs(int(fresh["size_base_lots"])) != qty
        ):

            return make_failure(
                operation, name, account,
                "BLINKTEST_POSITION_CHANGED",
                "Position changed during replacement; review protection.",
                position_action=CanonicalPositionActionResult(
                    operation=operation,
                    symbol=str(request["symbol"]),
                    verified=False,
                    price=_fmt(price),
                    status="unknown",
                    current_side=direction,
                ),
            )

        payload = _order_payload(
            client,
            market,
            side,
            native_kind,
            qty,
            trigger=trigger,
            reduce_only=True,
        )

        report = _submit_and_verify_order(
            client, payload, operation
        )

        final = _protection_rows(
            client,
            market,
            direction,
            classification,
        )

        verified = (
            report["verified"]
            and len(final) == 1
            and str(final[0]["client_order_id"])
            == report["client_order_id"]
            and int(final[0]["trigger_price_ticks"])
            == trigger
            and int(final[0]["remaining_size_base_lots"])
            == qty
        )

    result = CanonicalPositionActionResult(
        operation=operation,
        symbol=str(request["symbol"]),
        verified=verified,
        price=_fmt(price),
        removed=verified and price == 0,
        status="success" if verified else "unknown",
        current_side=direction,
        exchange_order_id=report.get(
            "exchange_order_id"
        ),
        message=(
            None if verified
            else "Review current TP/SL configuration."
        ),
    )

    if verified:

        return make_success(
            operation, name, account,
            position_action=result,
            data={"receipt": report},
        )

    return make_failure(
        operation, name, account,
        "BLINKTEST_PROTECTION_UNVERIFIED",
        "Review current protection before retrying.",
        position_action=result,
        data={"receipt": report},
    )
