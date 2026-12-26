"""Bitbase USDT perpetual futures trading adapter."""

from __future__ import annotations

from plugins.trade.canonical import native_funding_text

import inspect
import time
import uuid

from collections import defaultdict
from contextlib import contextmanager
from decimal import Decimal, ROUND_DOWN, ROUND_UP


# =====================================================
# Native Bitbase REST transport
# =====================================================

import hashlib
import hmac
import json
import re

from urllib.parse import urlencode, quote

import requests
from requests.adapters import HTTPAdapter
from dotenv import dotenv_values
from paths import env_file


BASE = "https://www.bitbase.com"
PREFIX = "/openapi/fapi/trade/v2"
MAX_BATCH = 100
TIMEOUT = 15

CREDENTIAL_PATTERN = re.compile(
    r"^BITBASE_([A-Z][A-Z0-9_]*)_(ACCESSKEY|PRIVATEKEY)$"
)

GET_ENDPOINTS = {
    "/public/symbol/detail",
    "/public/q/agg-ticker",
    "/public/q/depth",
    "/public/leverage-bracket/detail",
    "/balance/list",
    "/position/list",
    "/position/risk",
    "/order/list",
    "/order/detail",
    "/order/list-history",
    "/entrust/plan-list",
    "/entrust/track-list",
    "/entrust/profit-list",
}

POST_ENDPOINTS = {
    "/order/create",
    "/order/create-batch",
    "/order/cancel",
    "/entrust/cancel-plan",
    "/entrust/cancel-track",
    "/entrust/cancel-profit-stop",
    "/entrust/create-profit",
    "/entrust/update-profit-stop",
}


class BitbaseAPIError(RuntimeError):
    def __init__(self, code, status=None):
        value = str(code)

        self.code = (
            value if re.fullmatch(
                r"[A-Za-z0-9_.-]{1,80}", value
            ) else "unknown_error"
        )

        self.status = status

        super().__init__(
            f"BITBASE_API_ERROR: {self.code}; HTTP={status}"
        )


class IPv4Adapter(HTTPAdapter):
    """Use a local IPv4 bind without global socket changes."""

    def init_poolmanager(
        self, connections, maxsize, block=False, **kwargs
    ):
        kwargs["source_address"] = ("0.0.0.0", 0)

        return super().init_poolmanager(
            connections, maxsize, block=block, **kwargs
        )


def credential_map():
    found = {}

    for key, value in dotenv_values(
        env_file(), interpolate=False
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
        if row.get("accesskey") and row.get("privatekey")
    }


def list_accounts():
    return sorted(credential_map())


def signed_headers(
    access, secret, method, path,
    query="", body="", timestamp=None
):
    timestamp = str(
        timestamp if timestamp is not None
        else int(time.time() * 1000)
    )

    headers = {
        "validate-algorithms": "HmacSHA256",
        "validate-appkey": access,
        "validate-recvwindow": "5000",
        "validate-timestamp": timestamp,
    }

    auth = "&".join(
        f"{k}={v}" for k, v in sorted(headers.items())
    )

    parts = [auth, method.upper(), path]

    if query:
        parts.append(query)

    if body:
        parts.append(body)

    headers["validate-signature"] = hmac.new(
        secret.encode("utf-8"),
        "#".join(parts).encode("utf-8"),
        hashlib.sha256
    ).hexdigest()

    return headers


class BitbaseClient:

    def __init__(self, account):
        self.account = str(account).strip().lower()
        self.credentials = credential_map().get(self.account)

        if not self.credentials:
            raise ValueError("MISSING_BITBASE_CREDENTIALS")

        self.session = requests.Session()
        self.session.trust_env = False

        self.session.mount(
            BASE + "/",
            IPv4Adapter(max_retries=0)
        )

        self.last_request = 0.0

    def close(self):
        self.session.close()

    def request(
        self, method, endpoint,
        params=None, body="", content_type=None
    ):
        method = method.upper()

        allowed = (
            GET_ENDPOINTS if method == "GET"
            else POST_ENDPOINTS if method == "POST"
            else set()
        )

        if endpoint not in allowed:
            raise ValueError("BITBASE_ENDPOINT_NOT_ALLOWED")

        path = PREFIX + endpoint

        pairs = sorted(
            (str(k), str(v))
            for k, v in (params or {}).items()
            if v is not None and v != ""
        )

        signing_query = "&".join(
            f"{k}={v}" for k, v in pairs
        )

        url_query = urlencode(pairs, quote_via=quote)

        url = BASE + path

        if url_query:
            url += "?" + url_query

        # Conservative per-client rate control.
        delay = 0.25 - (
            time.monotonic() - self.last_request
        )

        if delay > 0:
            time.sleep(delay)

        headers = {"Accept": "application/json"}

        if not endpoint.startswith("/public/"):
            headers.update(signed_headers(
                self.credentials["accesskey"],
                self.credentials["privatekey"],
                method, path, signing_query, body
            ))

        if content_type:
            headers["Content-Type"] = content_type

        self.last_request = time.monotonic()

        try:
            response = self.session.request(
                method,
                url,
                headers=headers,
                data=body.encode("utf-8") if body else None,
                timeout=TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise BitbaseAPIError(
                type(exc).__name__
            ) from None

        try:
            data = response.json()
        except ValueError:
            raise BitbaseAPIError(
                "invalid_json", response.status_code
            ) from None

        if not isinstance(data, dict):
            raise BitbaseAPIError(
                "invalid_response", response.status_code
            )

        if (
            response.status_code != 200
            or data.get("returnCode") != 0
        ):
            error = data.get("error")

            error = (
                error if isinstance(error, dict) else {}
            )

            raise BitbaseAPIError(
                data.get("mc")
                or error.get("code")
                or "request_failed",
                response.status_code
            )

        return data.get("result")

    def get(self, endpoint, params=None):
        return self.request("GET", endpoint, params=params)

    def post_json(self, endpoint, payload):
        body = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False
        )

        return self.request(
            "POST",
            endpoint,
            body=body,
            content_type="application/json"
        )

    def create_batch(self, orders):

        if not 1 <= len(orders) <= MAX_BATCH:
            raise ValueError("BITBASE_INVALID_BATCH_SIZE")

        body = urlencode({
            "list": json.dumps(
                orders,
                separators=(",", ":"),
                ensure_ascii=False
            )
        }, quote_via=quote)

        return self.request(
            "POST",
            "/order/create-batch",
            body=body,
            content_type=(
                "application/x-www-form-urlencoded"
            )
        )

    def order_detail(self, client_id):
        return self.get(
            "/order/detail",
            {"clientOrderId": client_id}
        )

    def cancel_client_order(self, client_id):
        return self.post_json(
            "/order/cancel",
            {"clientOrderId": client_id}
        )


from ..canonical import (
    CanonicalPortfolioSummary,
    CanonicalPosition,
    CanonicalOrderGroup,
    CanonicalInstrument,
    CanonicalMarketPrice,
    make_success,
    make_failure,
    normalize_balance,
)

from ..ladder_math import (
    prepare_futures_ladder_plan,
    seal_confirmed_futures_plan,
)


name = "bitbase"

MAX_BATCH_ORDERS = 100

ORDER_SOURCES = {
    "regular": "/order/list",
    "plan": "/entrust/plan-list",
    "trailing": "/entrust/track-list",
    "profit": "/entrust/profit-list",
}




def _decimal(value):
    result = Decimal(str(value))

    if not result.is_finite():
        raise ValueError("BITBASE_INVALID_DECIMAL")

    return result


def _fmt(value):
    result = format(_decimal(value), "f")

    if "." in result:
        result = result.rstrip("0").rstrip(".")

    return result or "0"


def _number(row, key, default="0"):
    value = row.get(key)

    return _decimal(
        default if value is None or value == "" else value
    )


def _floor(value, step):
    return (
        _decimal(value) / step
    ).to_integral_value(rounding=ROUND_DOWN) * step


def _ceil(value, step):
    return (
        _decimal(value) / step
    ).to_integral_value(rounding=ROUND_UP) * step


@contextmanager
def _client(account):
    client = BitbaseClient(account)

    try:
        yield client
    finally:
        client.close()


def _native_symbol(value):
    value = str(value or "").strip().lower()

    value = value.replace("-", "_").replace("/", "_")

    if value.endswith("_usdt"):
        return value

    if value.endswith("usdt"):
        return value[:-4].rstrip("_") + "_usdt"

    if value.endswith("_usd"):
        return value[:-4] + "_usdt"

    if value.isalnum():
        return value + "_usdt"

    raise ValueError("BITBASE_INVALID_SYMBOL")


def _base(value):
    return _native_symbol(value).removesuffix("_usdt").upper()


def _requested_symbol(request):
    return (
        request.get("native_symbol")
        or request.get("exchange_instrument")
        or request.get("symbol")
        or request.get("requested_symbol")
    )


def _market(client, symbol):
    native = _native_symbol(symbol)

    row = client.get(
        "/public/symbol/detail",
        {"symbol": native},
    )

    if not isinstance(row, dict):
        raise ValueError("BITBASE_MARKET_NOT_FOUND")

    if str(row.get("symbol")).lower() != native:
        raise ValueError("BITBASE_INSTRUMENT_MISMATCH")

    if (
        row.get("contractType") != "PERPETUAL"
        or row.get("underlyingType") != "U_BASED"
        or str(row.get("quoteCoin")).lower() != "usdt"
    ):
        raise ValueError(
            "BITBASE_UNSUPPORTED_CONTRACT_TYPE"
        )

    if (
        _number(row, "contractSize") <= 0
        or _number(row, "minStepPrice") <= 0
        or _number(row, "minQty") <= 0
    ):
        raise ValueError("BITBASE_INVALID_MARKET_CONSTRAINTS")

    return row


def _ticker(client, market):
    row = client.get(
        "/public/q/agg-ticker",
        {"symbol": market["symbol"]},
    )

    if not isinstance(row, dict):
        raise ValueError("BITBASE_INVALID_TICKER")

    if row.get("s") != market["symbol"]:
        raise ValueError("BITBASE_TICKER_SYMBOL_MISMATCH")

    age = int(time.time() * 1000) - int(row["t"])

    if age < -5000 or age > 15000:
        raise ValueError("BITBASE_STALE_TICKER")

    for key in ("m", "bp", "ap"):
        if _number(row, key) <= 0:
            raise ValueError("BITBASE_INVALID_TICKER_PRICE")

    return row


def _contract_size(market):
    return _number(market, "contractSize")


def _size(market, contracts):
    return _decimal(contracts) * _contract_size(market)


def _wire_contracts(market, volume):
    contracts = _decimal(volume) / _contract_size(market)

    if contracts != contracts.to_integral_value():
        raise ValueError("BITBASE_INVALID_CONTRACT_INCREMENT")

    if contracts < _number(market, "minQty"):
        raise ValueError("BITBASE_BELOW_MINIMUM_CONTRACTS")

    return int(contracts)


def _instrument(market, requested):
    native = market["symbol"]
    base = _base(native)

    return CanonicalInstrument(
        requested_symbol=str(requested),
        symbol=base,
        display_name=native.upper(),
        native_symbol=native,
        display_symbol=base,
        base=base,
        quote="USDT",
        market_type="perp",
        price_increment=_fmt(
            market["minStepPrice"]
        ),
        size_increment=_fmt(
            _contract_size(market)
        ),
        minimum_size=_fmt(
            _size(market, market["minQty"])
        ),
        minimum_notional=_fmt(
            market["minNotional"]
        ),
    )


def _paginate(client, endpoint, params=None):
    rows = []
    page = 1
    total = None

    while page <= 100:
        result = client.get(
            endpoint,
            dict(
                params or {},
                page=page,
                size=100,
                state="UNFINISHED",
            ),
        )

        if not isinstance(result, dict):
            raise ValueError("BITBASE_INVALID_ORDER_PAGE")

        items = result.get("items")

        if not isinstance(items, list):
            raise ValueError("BITBASE_INVALID_ORDER_ITEMS")

        reported_total = int(result["total"])

        if total is None:
            total = reported_total
        elif total != reported_total:
            raise ValueError(
                "BITBASE_ORDER_SNAPSHOT_CHANGED"
            )

        rows.extend(items)

        if len(rows) == total:
            return rows

        if len(rows) > total or not items:
            raise ValueError(
                "BITBASE_INCONSISTENT_PAGINATION"
            )

        page += 1

    raise ValueError("BITBASE_PAGINATION_LIMIT")


def _orders(client, symbol=None):
    result = []

    for source, endpoint in ORDER_SOURCES.items():

        params = (
            {"symbol": symbol} if symbol else {}
        )

        for row in _paginate(client, endpoint, params):
            result.append(dict(
                row,
                _bitbase_source=source
            ))

    return result


def _position_rows(client):
    rows = client.get("/position/list")

    if not isinstance(rows, list):
        raise ValueError("BITBASE_INVALID_POSITIONS")

    return [
        row for row in rows
        if _number(row, "positionSize") > 0
        and str(row.get("symbol", "")).endswith("_usdt")
    ]


def _position_size(row):
    return (
        _number(row, "positionSize")
        * _number(row, "contractSize")
    )


def _position_pnl(row):
    side = str(row["positionSide"]).upper()

    if side not in {"LONG", "SHORT"}:
        raise ValueError("BITBASE_INVALID_POSITION_SIDE")

    direction = Decimal(1) if side == "LONG" else Decimal(-1)

    return (
        direction
        * _position_size(row)
        * (
            _number(row, "markPrice")
            - _number(row, "entryPrice")
        )
    )


def _positions(rows, orders=None):
    result = []
    orders = orders or []

    for row in rows:

        tp, sl = set(), set()

        if _number(row, "triggerProfitPrice") > 0:
            tp.add(_fmt(row["triggerProfitPrice"]))

        if _number(row, "triggerStopPrice") > 0:
            sl.add(_fmt(row["triggerStopPrice"]))

        for order in orders:

            if (
                order.get("symbol") != row["symbol"]
                or order.get("positionSide") != row["positionSide"]
                or order.get("_bitbase_source") != "profit"
            ):
                continue

            if _number(order, "triggerProfitPrice") > 0:
                tp.add(_fmt(order["triggerProfitPrice"]))

            if _number(order, "triggerStopPrice") > 0:
                sl.add(_fmt(order["triggerStopPrice"]))

        pnl = _position_pnl(row)

        result.append(CanonicalPosition(
            funding_amount=native_funding_text(row.get("totalFundFee")),
            symbol=_base(row["symbol"]),
            side=row["positionSide"].lower(),
            size=_fmt(_position_size(row)),
            entry_price=_fmt(row["entryPrice"]),
            mark=_fmt(row["markPrice"]),
            pnl=_fmt(pnl),
            pnl_usd=_fmt(pnl),
            exchange_instrument=row["symbol"],
            tp=next(iter(tp)) if len(tp) == 1 else None,
            sl=next(iter(sl)) if len(sl) == 1 else None,
            tp_count=len(tp),
            sl_count=len(sl),
        ))

    return result


def _balance(client, account):

    rows = client.get("/balance/list")

    if not isinstance(rows, list):
        raise ValueError("BITBASE_INVALID_BALANCE_RESPONSE")

    usdt = next(
        (
            row for row in rows
            if str(row.get("coin", "")).lower() == "usdt"
        ),
        None
    )

    if usdt is None:
        raise ValueError("BITBASE_USDT_BALANCE_NOT_FOUND")

    positions = _position_rows(client)

    wallet = _number(usdt, "walletBalance")

    pnl = sum(
        (_position_pnl(row) for row in positions),
        Decimal(0)
    )

    position_value = sum(
        (
            _position_size(row)
            * _number(row, "markPrice")
            for row in positions
        ),
        Decimal(0)
    )

    margin = None

    if all(
        field in usdt
        for field in ("crossedMargin", "isolatedMargin")
    ):
        margin = (
            _number(usdt, "crossedMargin")
            + _number(usdt, "isolatedMargin")
        )

    return make_success(
        "balance", name, account,

        balance=normalize_balance(wallet, "USDT"),

        portfolio_summary=CanonicalPortfolioSummary(
            account_value=normalize_balance(
                wallet + pnl, "USDT"
            ).value,

            withdrawable=None,

            margin_used=(
                normalize_balance(margin, "USDT").value
                if margin is not None else None
            ),

            total_position_value=normalize_balance(
                position_value, "USDT"
            ).value,

            unit="USDT",
        ),

        data={
            "wallet_balance": _fmt(wallet),
            "available_balance": _fmt(
                _number(usdt, "availableBalance")
            ),
            "unrealized_pnl_usdt": _fmt(pnl),
        },
    )


def _order_id(row):
    fields = {
        "regular": "orderId",
        "plan": "entrustId",
        "trailing": "trackId",
        "profit": "profitId",
    }

    return str(
        row[fields[row["_bitbase_source"]]]
    )


def _side(row):
    side = str(row.get("orderSide") or "").lower()

    if side in {"buy", "sell"}:
        return side

    position = str(row.get("positionSide") or "").lower()

    if position == "long":
        return "sell"

    if position == "short":
        return "buy"

    raise ValueError("BITBASE_INVALID_ORDER_SIDE")


def _reducing(row):

    if row["_bitbase_source"] == "profit":
        return True

    return (
        (_side(row) == "sell"
         and row.get("positionSide") == "LONG")
        or
        (_side(row) == "buy"
         and row.get("positionSide") == "SHORT")
    )


def _classification(row):
    source = row["_bitbase_source"]
    reducing = _reducing(row)

    if source == "regular":
        if row.get("orderType") == "LIMIT":
            return "other" if reducing else "entry_limit"
        return "other"

    if source == "profit":

        has_tp = _number(row, "triggerProfitPrice") > 0
        has_sl = _number(row, "triggerStopPrice") > 0

        if has_tp and not has_sl:
            return "take_profit"

        if has_sl and not has_tp:
            return "stop_loss"

        return "other"

    kind = str(row.get("entrustType") or "").upper()

    if reducing and "TAKE_PROFIT" in kind:
        return "take_profit"

    if reducing and "STOP" in kind:
        return "stop_loss"

    return "trigger"


def _order_price(row):
    source = row["_bitbase_source"]

    if source == "regular":
        return _number(row, "price")

    if source == "profit":

        classification = _classification(row)

        if classification == "take_profit":
            return _number(row, "triggerProfitPrice")

        if classification == "stop_loss":
            return _number(row, "triggerStopPrice")

        return Decimal(0)

    return (
        _number(row, "stopPrice")
        or _number(row, "activationPrice")
        or _number(row, "price")
    )


def _order_quantity(client, row, markets):

    native = row["symbol"]

    factor = _number(row, "contractSize")

    if factor <= 0:

        if native not in markets:
            markets[native] = _market(client, native)

        factor = _contract_size(markets[native])

    qty = _number(row, "origQty")

    if (
        row["_bitbase_source"] == "profit"
        and row.get("closeType") == "ALL"
    ):
        qty = _number(row, "positionSize")

    remaining = max(
        Decimal(0),
        qty - _number(row, "executedQty")
    )

    return factor * remaining


def _groups(client, orders):
    grouped = defaultdict(list)

    markets = {}

    for row in orders:
        grouped[(
            row["symbol"],
            _side(row),
            _classification(row),
            _reducing(row),
            row["_bitbase_source"],
            row.get("orderType")
            or row.get("entrustType")
            or row["_bitbase_source"],
        )].append(row)

    result = []

    for key, items in grouped.items():

        native, side, classification, reducing, source, kind = key

        quantities = [
            _order_quantity(client, row, markets)
            for row in items
        ]

        prices = [
            _order_price(row) for row in items
        ]

        total = sum(quantities, Decimal(0))

        valid_prices = [p for p in prices if p > 0]

        vwap = None

        if total > 0 and len(valid_prices) == len(items):
            vwap = _fmt(
                sum(
                    (p * q for p, q in zip(prices, quantities)),
                    Decimal(0)
                ) / total
            )

        common_price = (
            _fmt(valid_prices[0])
            if valid_prices
            and len(valid_prices) == len(items)
            and len(set(valid_prices)) == 1
            else None
        )

        result.append(CanonicalOrderGroup(
            symbol=_base(native),
            exchange_instrument=native,
            side=side,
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
                "TP/SL" if source == "profit"
                else str(kind).upper()
            ),
            reduce_only=reducing,
            trigger_price=(
                common_price if source != "regular"
                else None
            ),
            limit_price=(
                common_price if source == "regular"
                else None
            ),
            order_ids=[_order_id(row) for row in items],
        ))

    return sorted(
        result,
        key=lambda row: (
            row.symbol,
            row.side,
            row.classification
        )
    )


def _constraint_snapshot(client, account, request):

    side = str(request["side"]).lower()

    if side not in {"buy", "sell"}:
        raise ValueError("INVALID_SIDE")

    market = _market(
        client, _requested_symbol(request)
    )

    if not all(
        market.get(key) is True
        for key in (
            "tradeSwitch", "openSwitch", "isOpenApi"
        )
    ):
        raise ValueError("BITBASE_MARKET_DISABLED")

    ticker = _ticker(client, market)

    orders = _paginate(
        client,
        "/order/list",
        {"symbol": market["symbol"]},
    )

    tick = _number(market, "minStepPrice")

    step = _contract_size(market)

    slots = max(
        0,
        int(market["maxOpenOrders"]) - len(orders)
    )

    minimum_size = step * _number(market, "minQty")

    maximum_notional = _number(
        market, "maxNotional"
    )

    if maximum_notional <= 0:
        raise ValueError(
            "BITBASE_MAXIMUM_NOTIONAL_UNAVAILABLE"
        )

    requested_prices = [
        _decimal(request[key])
        for key in ("start_price", "end_price")
        if request.get(key) is not None
    ]

    reference_price = (
        max(requested_prices)
        if requested_prices
        else _decimal(ticker["m"])
    )

    maximum_size = _floor(
        maximum_notional / reference_price,
        step,
    )

    maximum_price = _floor(
        maximum_notional / minimum_size,
        tick,
    )

    return {
        "symbol": market["symbol"],
        "account": account,
        "market_id": market.get("id"),

        "contract_size": _fmt(step),

        "price_increment": _fmt(tick),
        "size_increment": _fmt(step),

        "minimum_size": _fmt(
            step * _number(market, "minQty")
        ),

        "minimum_notional": _fmt(
            market["minNotional"]
        ),

        "maximum_notional": _fmt(
            market["maxNotional"]
        ),

        "maximum_size": _fmt(maximum_size),

        "minimum_limit_price": _fmt(tick),
        "maximum_limit_price": _fmt(maximum_price),

        "maximum_size_reference_price": _fmt(
            reference_price
        ),

        "minimum_orders": 1,
        "maximum_orders": slots,

        "max_open_orders": int(
            market["maxOpenOrders"]
        ),

        "current_open_orders": len(orders),

        "multiplier_down": _fmt(
            market["multiplierDown"]
        ),

        "multiplier_up": _fmt(
            market["multiplierUp"]
        ),

        "mark_price": _fmt(ticker["m"]),
        "index_price": _fmt(ticker["i"]),
        "best_bid": _fmt(ticker["bp"]),
        "best_ask": _fmt(ticker["ap"]),

        "price_rounding": "nearest",
        "single_order": "midpoint",
        "allow_duplicate_prices": True,

        "maximum_batch_orders": MAX_BATCH_ORDERS,
    }


def ladder_constraints(request):

    account = str(request["account"]).lower()

    with _client(account) as client:

        return _constraint_snapshot(
            client, account, request
        )




def _plan_ladder(request):

    routed = dict(request, exchange=name)

    return finalize_ladder_plan(
        prepare_futures_ladder_plan(
            routed,
            ladder_constraints(routed)
        ),
        routed
    )


def _market_price(client, market, requested):

    ticker = _ticker(client, market)

    fields = _instrument(
        market, requested
    ).to_dict()

    fields.update({
        "market": market["symbol"],
        "mark_price": _fmt(ticker["m"]),
        "oracle_price": _fmt(ticker["i"]),
        "price": _fmt(ticker["m"]),
    })

    supported = inspect.signature(
        CanonicalMarketPrice
    ).parameters

    optional = {
        "bid": ticker["bp"],
        "ask": ticker["ap"],
        "best_bid": ticker["bp"],
        "best_ask": ticker["ap"],
        "bid_price": ticker["bp"],
        "ask_price": ticker["ap"],
        "last_price": ticker["c"],
        "volume_24h_quote": ticker.get("v"),
    }

    for key, value in optional.items():
        if key in supported and value is not None:
            fields[key] = _fmt(value)

    return CanonicalMarketPrice(**fields)


def _execute_readonly(request):

    operation = str(
        request.get("operation") or ""
    ).lower()

    account = str(
        request.get("account") or ""
    ).lower()

    try:

        if operation == "plan_ladder":
            return make_success(
                operation, name, account,
                data={"plan": _plan_ladder(request)}
            )

        with _client(account) as client:

            if operation == "balance":
                return _balance(client, account)

            if operation in {
                "positions_orders",
                "positions_management",
            }:

                orders = _orders(client)

                positions = _positions(
                    _position_rows(client),
                    orders,
                )

                if operation == "positions_management":
                    return make_success(
                        operation, name, account,
                        positions=positions
                    )

                return make_success(
                    operation, name, account,
                    positions=positions,
                    open_order_count=len(orders),
                    order_groups=_groups(client, orders),
                )

            if operation == "list_instruments":

                query = (
                    request.get("query")
                    or request.get("symbol")
                    or request.get("requested_symbol")
                )

                if not query:

                    # No documented complete market-list endpoint.
                    # Return markets observed in the account only.
                    symbols = {
                        row["symbol"]
                        for row in (
                            _position_rows(client)
                            + _orders(client)
                        )
                    }

                    instruments = [
                        _instrument(
                            _market(client, native), native
                        ).to_dict()
                        for native in sorted(symbols)
                    ]

                else:
                    instruments = [
                        _instrument(
                            _market(client, query),
                            query
                        ).to_dict()
                    ]

                return make_success(
                    operation, name, account,
                    data={"instruments": instruments}
                )

            if operation in {
                "resolve_instrument",
                "market_price"
            }:

                requested = _requested_symbol(request)

                market = _market(client, requested)

                if operation == "resolve_instrument":
                    return make_success(
                        operation, name, account,
                        instrument=_instrument(
                            market, requested
                        ),
                    )

                return make_success(
                    operation, name, account,
                    market_price=_market_price(
                        client, market, requested
                    ),
                )

        return make_failure(
            operation, name, account,
            "NOT_IMPLEMENTED",
            "Bitbase operation is not enabled yet.",
        )

    except BitbaseAPIError as exc:

        return make_failure(
            operation, name, account,
            "BITBASE_API_ERROR",
            str(exc),
        )

    except Exception as exc:

        message = str(exc)

        safe_message = (
            message
            if message.startswith(
                ("BITBASE_", "INVALID_", "MISSING_")
            ) and len(message) < 200
            else type(exc).__name__
        )

        return make_failure(
            operation, name, account,
            "BITBASE_REQUEST_ERROR",
            safe_message,
        )


# BITBASE_NATIVE_LADDER_EXECUTION_V1

import fcntl
import os

from paths import (
    journal_path,
    open_private_lock,
    atomic_write_text,
)

from ..canonical import CanonicalLadderResult

from ..ladder_math import confirmed_futures_children

from ..ladder_progress import emit_progress






@contextmanager
def _execution_lock(filename):

    fd = open_private_lock(
        journal_path(name, filename)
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
        )
    )


def _account_scope(client):

    return hashlib.sha256(
        client.credentials["accesskey"].encode()
    ).hexdigest()


def _client_id(digest, index):

    value = hashlib.sha256(
        f"{digest}:{index}".encode()
    ).hexdigest()

    return "LD" + value[:30]


def _validate_children(prices, sizes, snapshot):

    if not prices or len(prices) != len(sizes):
        raise ValueError("BITBASE_INVALID_LADDER_CHILDREN")

    if len(prices) > int(snapshot["maximum_orders"]):
        raise ValueError("BITBASE_MAX_OPEN_ORDERS")

    tick = _decimal(snapshot["price_increment"])
    step = _decimal(snapshot["size_increment"])

    min_size = _decimal(snapshot["minimum_size"])
    min_notional = _decimal(snapshot["minimum_notional"])
    max_notional = _decimal(snapshot["maximum_notional"])

    for price, size in zip(prices, sizes):

        price = _decimal(price)
        size = _decimal(size)

        if price <= 0 or price % tick != 0:
            raise ValueError(
                "BITBASE_INVALID_CHILD_PRICE_INCREMENT"
            )

        if size < min_size or size % step != 0:
            raise ValueError(
                "BITBASE_INVALID_CHILD_SIZE_INCREMENT"
            )

        notional = price * size

        if notional < min_notional:
            raise ValueError(
                "BITBASE_CHILD_BELOW_MINIMUM_NOTIONAL"
            )

        if max_notional > 0 and notional > max_notional:
            raise ValueError(
                "BITBASE_CHILD_ABOVE_MAXIMUM_NOTIONAL"
            )




def _wire_price(value):

    price = _decimal(value)
    wire = float(price)

    if _decimal(wire) != price:
        raise ValueError("BITBASE_PRICE_PRECISION_LOSS")

    return wire


def _wire_children(
    market, prices, sizes, side, digest, tif
):

    children = []

    for index, (price, size) in enumerate(
        zip(prices, sizes)
    ):

        children.append({
            "symbol": market["symbol"],

            "orderSide": side.upper(),

            "positionSide": (
                "LONG" if side == "buy" else "SHORT"
            ),

            "orderType": "LIMIT",
            "timeInForce": tif,

            "price": _wire_price(price),

            "origQty": _wire_contracts(market, size),

            "clientOrderId": _client_id(digest, index),
        })

    return children


def _matches_child(row, child):

    if not isinstance(row, dict):
        return False

    try:

        return (
            row.get("clientOrderId")
            == child["clientOrderId"]

            and row.get("symbol")
            == child["symbol"]

            and row.get("orderSide")
            == child["orderSide"]

            and row.get("positionSide")
            == child["positionSide"]

            and row.get("orderType")
            == child["orderType"]

            and _decimal(row["price"])
            == _decimal(child["price"])

            and _decimal(row["origQty"])
            == _decimal(child["origQty"])

            and bool(row.get("orderId"))
        )

    except (KeyError, ValueError, TypeError):
        return False


def _apply_receipt(report, row, child):

    if not _matches_child(row, child):
        return False

    state = str(
        row.get("state") or ""
    ).upper()

    executed = _number(row, "executedQty")

    report.update({
        "order_id": str(row["orderId"]),
        "exchange_state": state,
        "executed_contracts": _fmt(executed),
    })

    if state == "FILLED":
        report["status"] = "filled"

    elif state in {"NEW", "PARTIALLY_FILLED"}:
        report["status"] = "accepted"

    elif state in {
        "CANCELED", "CANCELLED",
        "REJECTED", "EXPIRED"
    }:
        report["status"] = (
            "accepted" if executed > 0 else "rejected"
        )

    else:
        return False

    return True


def _progress(callback, reports, total, status):

    try:

        emit_progress(
            callback,
            status=status,
            placed=sum(
                row["status"] in {"accepted", "filled"}
                for row in reports
            ),
            total=total,
        )

    except Exception:
        pass


def _history_receipts(client, symbol, started_ms):

    params = {
        "symbol": symbol,
        "limit": 200,
        "direction": "NEXT",
        "startTime": max(0, started_ms - 60000),
    }

    result = {}

    for _ in range(10):

        data = client.get(
            "/order/list-history",
            params
        )

        if not isinstance(data, dict):
            break

        items = data.get("items") or []

        for row in items:

            cid = row.get("clientOrderId")

            if cid:
                result[cid] = row

        if not data.get("hasNext") or not items:
            break

        params["id"] = str(items[-1]["orderId"])

    return result


def _reconcile_batch_children(
    client, children, reports, started_ms, callback
):

    symbol = children[0]["symbol"]

    unresolved = {
        index
        for index, report in enumerate(reports)
        if report["status"] == "unknown"
    }

    # Reconcile the complete native submission,
    # preferably using collective exchange snapshots.
    for attempt in range(3):

        if not unresolved:
            break

        try:
            rows = _paginate(
                client,
                "/order/list",
                {"symbol": symbol},
            )

            indexed = {
                row.get("clientOrderId"): row
                for row in rows
            }

            for index in list(unresolved):

                child = children[index]

                row = indexed.get(
                    child["clientOrderId"]
                )

                if _apply_receipt(
                    reports[index], row, child
                ):
                    unresolved.remove(index)

        except (BitbaseAPIError, ValueError):
            pass

        _progress(
            callback,
            reports,
            len(children),
            "reconciling",
        )

        if unresolved:
            time.sleep(0.5)

    # Orders filled or canceled quickly may be visible
    # only in historical orders.
    if unresolved:

        try:
            history = _history_receipts(
                client, symbol, started_ms
            )

            for index in list(unresolved):

                child = children[index]

                if _apply_receipt(
                    reports[index],
                    history.get(child["clientOrderId"]),
                    child,
                ):
                    unresolved.remove(index)

        except (BitbaseAPIError, ValueError):
            pass

    # Individual lookup only for outstanding receipts.
    for index in list(unresolved):

        child = children[index]

        try:

            row = client.order_detail(
                child["clientOrderId"]
            )

            if _apply_receipt(
                reports[index], row, child
            ):
                unresolved.remove(index)

        except BitbaseAPIError as exc:

            reports[index]["error"] = exc.code

            if exc.code.startswith("AUTH_"):
                break

        _progress(
            callback,
            reports,
            len(children),
            "reconciling",
        )

    return reports


def _submit_native_ladder(
    client, children, journal, record, callback
):

    reports = [
        {
            "client_order_id": child["clientOrderId"],
            "status": "unsubmitted",
        }
        for child in children
    ]

    batch_count = 0

    started_ms = int(time.time() * 1000)

    for start in range(
        0, len(children), MAX_BATCH_ORDERS
    ):

        stop = min(
            start + MAX_BATCH_ORDERS,
            len(children),
        )

        batch = children[start:stop]

        batch_count += 1

        # Mark attempts durably before transmitting.
        for index in range(start, stop):
            reports[index]["status"] = "unknown"
            reports[index]["batch"] = batch_count

        record["reports"] = reports

        _save_journal(journal, record)

        stop_submitting = False

        try:

            # Shared by all accounts and both frontends.
            with _execution_lock(
                "native-batch-rate.lock"
            ):

                time.sleep(0.18)

                ack = client.create_batch(batch)

            for index in range(start, stop):
                reports[index]["batch_acknowledged"] = (
                    ack is True
                )

        except BitbaseAPIError as exc:

            for index in range(start, stop):
                reports[index]["error"] = exc.code

            if (
                exc.code.startswith("AUTH_")
                or exc.status == 429
            ):
                stop_submitting = True

        record["reports"] = reports

        _save_journal(journal, record)

        _progress(
            callback,
            reports,
            len(children),
            "submitting",
        )

        if stop_submitting:
            break

    # No automatic replay of order-creation requests.
    reports = _reconcile_batch_children(
        client,
        children,
        reports,
        started_ms,
        callback,
    )

    return reports, batch_count


def _execute_ladder(account, request):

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

    if snapshot.get("account") != account:
        raise ValueError(
            "BITBASE_CONFIRMED_ACCOUNT_MISMATCH"
        )

    digest = str(plan["_confirmation_digest"])

    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError(
            "BITBASE_INVALID_CONFIRMATION_DIGEST"
        )

    side = str(request["side"]).lower()

    if side not in {"buy", "sell"}:
        raise ValueError("INVALID_SIDE")

    tif = str(
        plan.get("_bitbase_time_in_force") or "GTC"
    ).upper()

    if tif != str(
        request.get("time_in_force") or "GTC"
    ).upper():
        raise ValueError(
            "BITBASE_TIME_IN_FORCE_MISMATCH"
        )

    with _client(account) as client:

        scope = _account_scope(client)

        with _execution_lock(
            scope + "-account.lock"
        ):

            journal = journal_path(
                name,
                scope + "-" + digest + ".json"
            )

            if journal.exists():
                raise ValueError(
                    "BITBASE_CONFIRMATION_ALREADY_EXECUTED"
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

                if str(fresh.get(field)) != str(
                    snapshot.get(field)
                ):
                    raise ValueError(
                        "BITBASE_CONFIRMED_INSTRUMENT_CHANGED"
                    )

            _validate_children(
                prices, sizes, fresh
            )

            market = _market(
                client, fresh["symbol"]
            )

            if tif not in str(
                market["supportTimeInForce"]
            ).split(","):
                raise ValueError(
                    "BITBASE_UNSUPPORTED_TIME_IN_FORCE"
                )

            children = _wire_children(
                market,
                prices,
                sizes,
                side,
                digest,
                tif,
            )

            record = {
                "exchange": name,
                "account": account,
                "operation": "ladder",
                "confirmation_digest": digest,
                "state": "pending",
                "created_at": int(time.time()),
                "children": children,
            }

            _save_journal(journal, record)

            reports, batch_count = _submit_native_ladder(
                client,
                children,
                journal,
                record,
                request.get("on_progress"),
            )

            accepted = [
                index
                for index, report in enumerate(reports)
                if report["status"] in {
                    "accepted", "filled"
                }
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
                        (
                            _decimal(sizes[index])
                            for index in accepted
                        ),
                        Decimal(0)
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
                    reports[index]["order_id"]
                    for index in accepted
                    if reports[index].get("order_id")
                ],

                batches=reports,

                rate_limited=any(
                    report.get("error")
                    in {"rate_limited", "request_failed"}
                    for report in reports
                ),
            )

            record["reports"] = reports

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
                "BITBASE_LADDER_INCOMPLETE",
                "Review individual order receipts; "
                "do not blindly retry.",
                ladder=result,
            )




# BITBASE_SINGLE_AND_CANCEL_V1

from ..canonical import (
    CanonicalOrderResult,
    CanonicalCancelGroupResult,
)






def _boolean(value):

    if value is True:
        return True

    if value is False or value is None:
        return False

    text = str(value).strip().lower()

    if text in {"1", "true"}:
        return True

    if text in {"0", "false"}:
        return False

    raise ValueError("BITBASE_INVALID_BOOLEAN")


def _market_for_request(client, request):

    market = _market(
        client, _requested_symbol(request)
    )

    requested = request.get("symbol")

    if requested and (
        _native_symbol(requested)
        != market["symbol"]
    ):
        raise ValueError(
            "BITBASE_INSTRUMENT_IDENTITY_MISMATCH"
        )

    return market


def _operation_digest(operation, request):

    request_id = str(
        request.get("request_id") or uuid.uuid4().hex
    )

    return hashlib.sha256(
        f"{operation}:{request_id}".encode()
    ).hexdigest()


def _write_operation_journal(
    client, operation, digest, payload
):

    path = journal_path(
        name,
        _account_scope(client)
        + "-"
        + digest
        + ".json"
    )

    if path.exists():
        raise ValueError(
            "BITBASE_CONFIRMATION_ALREADY_EXECUTED"
        )

    record = {
        "exchange": name,
        "account": client.account,
        "operation": operation,
        "created_at": int(time.time()),
        "state": "pending",
        "payload": payload,
    }

    _save_journal(path, record)

    return path, record


def _finish_operation(
    path, record, result, unresolved=False
):

    record["updated_at"] = int(time.time())

    record["state"] = (
        "unresolved" if unresolved else "resolved"
    )

    record["result"] = result.to_dict()

    _save_journal(path, record)


def _matches_single_order(row, child):

    if not isinstance(row, dict):
        return False

    if child["orderType"] == "LIMIT":
        return _matches_child(row, child)

    try:
        return (
            row.get("clientOrderId")
            == child["clientOrderId"]

            and row.get("symbol") == child["symbol"]

            and row.get("orderSide") == child["orderSide"]

            and row.get("positionSide")
            == child["positionSide"]

            and row.get("orderType") == "MARKET"

            and _decimal(row["origQty"])
            == _decimal(child["origQty"])

            and bool(row.get("orderId"))
        )

    except (ValueError, KeyError, TypeError):
        return False


def _submit_single_order(client, child):

    report = {
        "client_order_id": child["clientOrderId"],
        "status": "unknown",
        "executed_contracts": "0",
    }

    order_id = None

    try:

        acknowledgment = client.post_json(
            "/order/create", child
        )

        if acknowledgment:
            order_id = str(acknowledgment)
            report["acknowledged_order_id"] = order_id

    except BitbaseAPIError as exc:

        report["error"] = exc.code

        # Auth failures cannot have placed an order.
        if exc.code.startswith("AUTH_"):
            report["status"] = "rejected"
            return report

    # Never replay an ambiguous write.
    for attempt in range(10):

        try:

            row = client.order_detail(
                child["clientOrderId"]
            )

            if (
                not _matches_single_order(row, child)
                and order_id
            ):

                row = client.get(
                    "/order/detail",
                    {"orderId": order_id}
                )

            if _matches_single_order(row, child):

                executed = _number(
                    row, "executedQty"
                )

                state = str(
                    row.get("state") or ""
                ).upper()

                report.update({
                    "order_id": str(row["orderId"]),
                    "exchange_state": state,
                    "executed_contracts": _fmt(executed),
                    "average_price": _fmt(
                        _number(row, "avgPrice")
                    ),
                })

                if state == "FILLED":
                    report["status"] = "filled"
                    return report

                if (
                    child["orderType"] == "LIMIT"
                    and state in {
                        "NEW", "PARTIALLY_FILLED"
                    }
                ):
                    report["status"] = "accepted"
                    return report

                if state in {
                    "CANCELED", "CANCELLED",
                    "EXPIRED", "REJECTED"
                }:

                    report["status"] = (
                        "partial"
                        if executed > 0 else "rejected"
                    )

                    return report

        except BitbaseAPIError as exc:

            report["error"] = exc.code

            if exc.code.startswith("AUTH_"):
                break

        time.sleep(0.5)

    return report


def _target_position(client, market, direction):

    rows = [
        row for row in _position_rows(client)
        if row.get("symbol") == market["symbol"]
        and row.get("positionSide") == direction.upper()
    ]

    if len(rows) != 1:
        raise ValueError(
            "BITBASE_POSITION_NOT_UNIQUE_OR_NOT_FOUND"
        )

    return rows[0]


def _execute_single(
    client, account, operation, request
):

    market = _market_for_request(client, request)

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
    ).upper()

    if kind not in {"LIMIT", "MARKET"}:
        raise ValueError(
            "BITBASE_INVALID_ORDER_TYPE"
        )

    volume = _decimal(
        request.get("volume")
        or request.get("size")
        or request.get("quantity")
    )

    contracts = _wire_contracts(market, volume)

    reducing = _boolean(
        request.get(
            "reduce_only",
            request.get("reduceOnly", False)
        )
    )

    if reducing:

        direction = (
            "LONG" if side == "sell" else "SHORT"
        )

        position = _target_position(
            client, market, direction
        )

        if contracts > _number(
            position, "availableCloseSize"
        ):
            raise ValueError(
                "BITBASE_EXCEEDS_AVAILABLE_CLOSE_QUANTITY"
            )

    else:

        direction = (
            "LONG" if side == "buy" else "SHORT"
        )

        if not market.get("openSwitch"):
            raise ValueError(
                "BITBASE_OPENING_DISABLED"
            )

    if (
        market.get("tradeSwitch") is not True
        or market.get("isOpenApi") is not True
    ):
        raise ValueError("BITBASE_MARKET_DISABLED")

    ticker = _ticker(client, market)

    price = Decimal(0)

    if kind == "LIMIT":

        price = _decimal(request["price"])

        tick = _number(market, "minStepPrice")

        if price <= 0 or price % tick != 0:
            raise ValueError(
                "BITBASE_INVALID_LIMIT_PRICE"
            )

        orders = _paginate(
            client,
            "/order/list",
            {"symbol": market["symbol"]},
        )

        if len(orders) >= int(
            market["maxOpenOrders"]
        ):
            raise ValueError(
                "BITBASE_MAX_OPEN_ORDERS"
            )

        tif = str(
            request.get("time_in_force") or "GTC"
        ).upper()

        if tif not in {"GTC", "GTX"}:
            raise ValueError(
                "BITBASE_UNSUPPORTED_LIMIT_TIF"
            )

        reference = price

    else:

        tif = "IOC"

        reference = (
            _number(ticker, "ap")
            if side == "buy"
            else _number(ticker, "bp")
        )

    if tif not in str(
        market["supportTimeInForce"]
    ).split(","):
        raise ValueError("BITBASE_UNSUPPORTED_TIF")

    notional = reference * volume

    if not reducing and notional < _number(
        market, "minNotional"
    ):
        raise ValueError(
            "BITBASE_BELOW_MINIMUM_NOTIONAL"
        )

    if notional > _number(
        market, "maxNotional"
    ):
        raise ValueError(
            "BITBASE_ABOVE_MAXIMUM_NOTIONAL"
        )

    digest = _operation_digest(
        operation, request
    )

    child = {
        "symbol": market["symbol"],
        "orderSide": side.upper(),
        "positionSide": direction,
        "orderType": kind,
        "timeInForce": tif,
        "origQty": contracts,
        "reduceOnly": reducing,
        "clientOrderId": _client_id(digest, 0),
    }

    if kind == "LIMIT":
        child["price"] = _wire_price(price)

    path, record = _write_operation_journal(
        client,
        operation,
        digest,
        {"order": child},
    )

    report = _submit_single_order(client, child)

    executed = _decimal(
        report.get("executed_contracts", "0")
    )

    if kind == "MARKET":

        verified = (
            report["status"] == "filled"
            and executed == contracts
        )

        submitted_volume = _size(
            market, executed
        )

        submitted_price = _decimal(
            report.get("average_price", "0")
        )

    else:

        verified = report["status"] in {
            "accepted", "filled"
        }

        submitted_volume = (
            volume if verified else Decimal(0)
        )

        submitted_price = (
            price if verified else Decimal(0)
        )

    result = CanonicalOrderResult(
        symbol=str(request["symbol"]),
        side=side,
        order_type=kind.lower(),

        requested_volume=_fmt(volume),
        requested_price=_fmt(price),

        submitted_volume=_fmt(submitted_volume),
        submitted_price=_fmt(submitted_price),

        verified=verified,
        status=report["status"],

        exchange_order_id=report.get("order_id"),
        client_order_id=child["clientOrderId"],
    )

    record["report"] = report

    _finish_operation(
        path, record, result,
        unresolved=report["status"] == "unknown"
    )

    if verified:

        return make_success(
            operation, name, account,
            order=result,
            data={"report": report},
        )

    return make_failure(
        operation, name, account,
        "BITBASE_ORDER_NOT_FULLY_VERIFIED",
        "Review the order and fill status.",
        order=result,
        data={"report": report},
    )


CANCEL_ENDPOINTS = {
    "regular": (
        "/order/cancel", "orderId"
    ),
    "plan": (
        "/entrust/cancel-plan", "entrustId"
    ),
    "trailing": (
        "/entrust/cancel-track", "trackId"
    ),
    "profit": (
        "/entrust/cancel-profit-stop", "profitId"
    ),
}


def _cancel_matches(row, symbol, side, kind):

    if row["symbol"] != symbol:
        return False

    if side != "all" and _side(row) != side:
        return False

    classification = _classification(row)

    if kind == "all":
        return True

    if kind in {
        "tp", "take_profit", "take_profit_market"
    }:
        return classification == "take_profit"

    if kind in {
        "sl", "stop_loss", "stop_market"
    }:
        return classification == "stop_loss"

    if kind in {
        "entry_limit", "trigger", "other"
    }:
        return classification == kind

    if kind == "limit":
        return (
            row["_bitbase_source"] == "regular"
            and row.get("orderType") == "LIMIT"
        )

    if kind == "market":
        return (
            row["_bitbase_source"] == "regular"
            and row.get("orderType") == "MARKET"
        )

    return row["_bitbase_source"] == kind


def _execute_cancel_group(
    client, account, operation, request
):

    market = _market_for_request(client, request)

    side = str(
        request.get("side") or ""
    ).lower()

    kind = str(
        request.get("order_type") or ""
    ).lower()

    if side not in {"buy", "sell", "all"} or not kind:
        raise ValueError(
            "BITBASE_EXACT_CANCEL_SCOPE_REQUIRED"
        )

    rows = _orders(client)

    active_ids = {}

    for row in rows:

        oid = _order_id(row)

        if oid in active_ids:
            raise ValueError(
                "BITBASE_DUPLICATE_NATIVE_ORDER_ID"
            )

        active_ids[oid] = row

    matching = {
        oid: row
        for oid, row in active_ids.items()
        if _cancel_matches(
            row, market["symbol"], side, kind
        )
    }

    selected = request.get("order_ids")

    if selected is not None:

        if not isinstance(selected, (list, tuple)):
            raise ValueError(
                "BITBASE_INVALID_CANCEL_IDS"
            )

        ids = list(dict.fromkeys(
            str(value) for value in selected
        ))

        if not all(
            re.fullmatch(r"[0-9]+", oid)
            for oid in ids
        ):
            raise ValueError(
                "BITBASE_INVALID_CANCEL_ID"
            )

        for oid in ids:

            if (
                oid in active_ids
                and oid not in matching
            ):
                raise ValueError(
                    "BITBASE_CANCEL_SCOPE_MISMATCH"
                )

    else:

        if kind == "limit" and len({
            _classification(row)
            for row in matching.values()
        }) > 1:
            raise ValueError(
                "BITBASE_AMBIGUOUS_LIMIT_CANCEL_GROUP"
            )

        ids = list(matching)

    digest = _operation_digest(
        operation, request
    )

    path, record = _write_operation_journal(
        client, operation, digest,
        {
            "symbol": market["symbol"],
            "side": side,
            "order_type": kind,
            "order_ids": ids,
        }
    )

    receipts = []

    for oid in ids:

        if oid not in matching:

            receipts.append({
                "order_id": oid,
                "status": "already_absent",
            })

            continue

        row = matching[oid]

        endpoint, field = CANCEL_ENDPOINTS[
            row["_bitbase_source"]
        ]

        receipt = {
            "order_id": oid,
            "source": row["_bitbase_source"],
            "status": "unknown",
        }

        try:

            result = client.post_json(
                endpoint, {field: oid}
            )

            if str(result) == oid:
                receipt["status"] = "acknowledged"

        except BitbaseAPIError as exc:

            receipt["error"] = exc.code

        receipts.append(receipt)

        record["receipts"] = receipts

        _save_journal(path, record)

    remaining = set(ids)

    verified_snapshot = False

    for attempt in range(12):

        try:

            fresh = _orders(client)

            live_ids = {
                _order_id(row) for row in fresh
            }

            remaining = set(ids) & live_ids

            verified_snapshot = True

            if not remaining:
                break

        except (BitbaseAPIError, ValueError):
            verified_snapshot = False

        time.sleep(0.6)

    verified = (
        verified_snapshot
        and not remaining
    )

    absent = (
        len(ids) - len(remaining)
        if verified_snapshot else 0
    )

    acknowledged = sum(
        receipt["status"] == "acknowledged"
        for receipt in receipts
    )

    result = CanonicalCancelGroupResult(
        symbol=str(request["symbol"]),
        side=side,

        targeted_order_count=len(ids),
        cancelled_order_count=acknowledged,
        confirmed_absent_count=absent,
        remaining_target_count=len(ids) - absent,

        verified=verified,

        partial=(
            not verified and absent > 0
        ),

        status=(
            "success" if verified
            else "partial" if absent else "unknown"
        ),

        batch_count=len(receipts),

        batches=receipts,

        requested_cancel_count=len(ids),
        verified_cancel_count=absent,

        rate_limited=any(
            receipt.get("error") == "rate_limited"
            for receipt in receipts
        ),
    )

    _finish_operation(
        path, record, result,
        unresolved=not verified
    )

    if verified:

        return make_success(
            operation, name, account,
            cancel_group=result
        )

    return make_failure(
        operation, name, account,
        "BITBASE_CANCEL_INCOMPLETE",
        "Some requested cancellations remain unverified.",
        cancel_group=result,
    )




# BITBASE_POSITION_MANAGEMENT_V1

from ..canonical import CanonicalPositionActionResult






def _position_direction(value):

    value = str(value or "").lower()

    if value in {"long", "buy"}:
        return "LONG"

    if value in {"short", "sell"}:
        return "SHORT"

    raise ValueError(
        "BITBASE_POSITION_SIDE_REQUIRED"
    )


def _remaining_position(client, market, direction):

    rows = [
        row for row in _position_rows(client)
        if row.get("symbol") == market["symbol"]
        and row.get("positionSide") == direction
    ]

    if len(rows) > 1:
        raise ValueError(
            "BITBASE_POSITION_NOT_UNIQUE"
        )

    if not rows:
        return Decimal(0)

    return _position_size(rows[0])


def _execute_close(client, account, request):

    market = _market_for_request(
        client, request
    )

    direction = _position_direction(
        request.get("side")
    )

    position = _target_position(
        client, market, direction
    )

    quantity = _number(
        position, "positionSize"
    )

    available = _number(
        position, "availableCloseSize"
    )

    volume = _position_size(position)

    expected = request.get(
        "expected_position_size"
    )

    if (
        expected is not None
        and _decimal(expected) != volume
    ):
        raise ValueError(
            "BITBASE_POSITION_SIZE_CHANGED"
        )

    if available < quantity:
        raise ValueError(
            "BITBASE_POSITION_HAS_RESERVED_CLOSE_QUANTITY"
        )

    ticker = _ticker(client, market)

    side = (
        "SELL" if direction == "LONG" else "BUY"
    )

    reference = _number(
        ticker, "bp" if side == "SELL" else "ap"
    )

    if (
        volume * reference
        > _number(market, "maxNotional")
    ):
        raise ValueError(
            "BITBASE_POSITION_EXCEEDS_SINGLE_ORDER_LIMIT"
        )

    digest = _operation_digest(
        "close_position", request
    )

    child = {
        "symbol": market["symbol"],
        "orderSide": side,
        "positionSide": direction,
        "orderType": "MARKET",
        "timeInForce": "IOC",
        "origQty": _wire_contracts(market, volume),
        "reduceOnly": True,
        "clientOrderId": _client_id(digest, 0),
    }

    path, record = _write_operation_journal(
        client,
        "close_position",
        digest,
        {
            "previous_position": _fmt(volume),
            "order": child,
        }
    )

    report = _submit_single_order(client, child)

    remaining = None

    for attempt in range(12):

        try:

            remaining = _remaining_position(
                client, market, direction
            )

            if remaining == 0:
                break

        except BitbaseAPIError:
            pass

        time.sleep(0.5)

    executed = _decimal(
        report.get("executed_contracts", "0")
    )

    verified = (
        remaining == 0
        and executed == quantity
        and report["status"] == "filled"
    )

    result = CanonicalPositionActionResult(
        operation="close_position",
        symbol=str(request["symbol"]),
        verified=verified,

        status=(
            "success" if verified
            else "partial" if executed > 0
            else "unknown"
        ),

        current_side=direction.lower(),

        current_size=(
            _fmt(remaining)
            if remaining is not None else None
        ),
    )

    record["report"] = report

    _finish_operation(
        path, record, result,
        unresolved=not verified
    )

    if verified:

        return make_success(
            "close_position",
            name, account,
            position_action=result,
            data={"report": report},
        )

    return make_failure(
        "close_position",
        name, account,
        "BITBASE_CLOSE_NOT_VERIFIED",
        "Review actual position and order fill status.",
        position_action=result,
        data={"report": report},
    )


def _profit_rows(client, market, direction):

    rows = _paginate(
        client,
        "/entrust/profit-list",
        {
            "symbol": market["symbol"],
            "positionSide": direction,
        }
    )

    return [
        row for row in rows
        if row.get("symbol") == market["symbol"]
        and row.get("positionSide") == direction
    ]


def _protection_pair(row):

    row = row or {}

    return (
        _number(row, "triggerProfitPrice"),
        _number(row, "triggerStopPrice"),
    )


def _protection_payload(
    market, direction, row,
    operation, price
):

    old_tp, old_sl = _protection_pair(row)

    tp = price if operation == "set_tp" else old_tp
    sl = price if operation == "set_sl" else old_sl

    payload = {
        "symbol": market["symbol"],
        "positionSide": direction,
        "closeType": "ALL",

        "triggerPriceType": (
            row.get("triggerPriceType")
            if row else None
        ) or "MARK_PRICE",
    }

    for prefix, leg, value in (
        ("profit", "set_tp", tp),
        ("stop", "set_sl", sl),
    ):

        if value <= 0:
            continue

        field = (
            "triggerProfitPrice"
            if prefix == "profit"
            else "triggerStopPrice"
        )

        payload[field] = _wire_price(value)

        if leg == operation or not row:

            payload[
                prefix + "DelegateOrderType"
            ] = "MARKET"

            payload[
                prefix + "DelegateTimeInForce"
            ] = "IOC"

        else:

            # Preserve the opposite leg's execution settings.
            for suffix in (
                "DelegateOrderType",
                "DelegateTimeInForce",
                "DelegatePrice",
            ):

                key = prefix + suffix

                if row.get(key) is not None:
                    payload[key] = row[key]

    return payload, tp, sl


def _verify_protection(
    client, market, direction,
    expected_tp, expected_sl, attempts=10
):

    last = []

    for attempt in range(attempts):

        try:

            rows = _profit_rows(
                client, market, direction
            )

            last = [
                row for row in rows
                if row.get("closeType") == "ALL"
            ]

            if expected_tp == 0 and expected_sl == 0:

                if not last:
                    return True, last

            elif len(last) == 1:

                tp, sl = _protection_pair(last[0])

                if (
                    tp == expected_tp
                    and sl == expected_sl
                ):
                    return True, last

        except (BitbaseAPIError, ValueError):
            pass

        time.sleep(0.6)

    return False, last


def _execute_protection(
    client, account, operation, request
):

    market = _market_for_request(
        client, request
    )

    direction = _position_direction(
        request.get("side")
    )

    position = _target_position(
        client, market, direction
    )

    price = _decimal(request["price"])

    if price < 0:
        raise ValueError(
            "BITBASE_INVALID_PROTECTION_PRICE"
        )

    tick = _number(
        market, "minStepPrice"
    )

    if price > 0 and price % tick != 0:
        raise ValueError(
            "BITBASE_INVALID_TRIGGER_INCREMENT"
        )

    rows = _profit_rows(
        client, market, direction
    )

    full = [
        row for row in rows
        if row.get("closeType") == "ALL"
    ]

    if len(full) > 1:
        raise ValueError(
            "BITBASE_MULTIPLE_FULL_POSITION_PROTECTIONS"
        )

    # Do not silently overwrite independent fixed-size
    # protective orders.
    target_field = (
        "triggerProfitPrice"
        if operation == "set_tp"
        else "triggerStopPrice"
    )

    for row in rows:

        if (
            row.get("closeType") != "ALL"
            and _number(row, target_field) > 0
        ):
            raise ValueError(
                "BITBASE_FIXED_PROTECTION_REQUIRES_EXACT_MANAGEMENT"
            )

    old = full[0] if full else None

    old_tp, old_sl = _protection_pair(old)

    if old is None and (
        _number(position, "triggerProfitPrice") > 0
        or _number(position, "triggerStopPrice") > 0
    ):
        raise ValueError(
            "BITBASE_POSITION_PROTECTION_SNAPSHOT_INCOMPLETE"
        )

    payload, expected_tp, expected_sl = (
        _protection_payload(
            market, direction, old,
            operation, price
        )
    )

    if price > 0:

        ticker = _ticker(client, market)

        reference_field = {
            "MARK_PRICE": "m",
            "LATEST_PRICE": "c",
            "INDEX_PRICE": "i",
        }.get(payload["triggerPriceType"])

        if not reference_field:
            raise ValueError(
                "BITBASE_UNKNOWN_TRIGGER_REFERENCE"
            )

        reference = _number(
            ticker, reference_field
        )

        above = (
            direction == "LONG"
            and operation == "set_tp"
        ) or (
            direction == "SHORT"
            and operation == "set_sl"
        )

        if (
            above and price <= reference
        ) or (
            not above and price >= reference
        ):
            raise ValueError(
                "BITBASE_INVALID_PROTECTION_TRIGGER"
            )

    digest = _operation_digest(
        operation, request
    )

    path, record = _write_operation_journal(
        client, operation, digest,
        {
            "old_profit_id": (
                str(old["profitId"]) if old else None
            ),
            "old_tp": _fmt(old_tp),
            "old_sl": _fmt(old_sl),
            "target_tp": _fmt(expected_tp),
            "target_sl": _fmt(expected_sl),
            "payload": payload,
        }
    )

    receipt = {}

    verified = False
    final_rows = []

    if (expected_tp, expected_sl) == (old_tp, old_sl):

        verified, final_rows = _verify_protection(
            client, market, direction,
            expected_tp, expected_sl
        )

    else:

        try:

            if expected_tp == 0 and expected_sl == 0:

                if old:

                    receipt["cancel"] = client.post_json(
                        "/entrust/cancel-profit-stop",
                        {
                            "profitId": str(old["profitId"])
                        }
                    )

            elif old:

                update = dict(payload)

                update.pop("symbol", None)
                update.pop("positionSide", None)

                update["profitId"] = str(
                    old["profitId"]
                )

                # The native API does not accept zero prices.
                # Omit the leg being removed while supplying
                # the retained protection configuration.
                receipt["update"] = client.post_json(
                    "/entrust/update-profit-stop",
                    update
                )

            else:

                payload["clientOrderId"] = _client_id(
                    digest, 0
                )

                receipt["create"] = client.post_json(
                    "/entrust/create-profit",
                    payload
                )

        except BitbaseAPIError as exc:

            receipt["error"] = exc.code

        record["receipt"] = receipt

        _save_journal(path, record)

        verified, final_rows = _verify_protection(
            client, market, direction,
            expected_tp, expected_sl
        )

        # Some venues retain omitted update fields.
        # If both original legs are unchanged, attempt
        # a separately verified replacement before
        # removing the original combined protection.
        if (
            not verified
            and price == 0
            and old
            and expected_tp + expected_sl > 0
            and len(final_rows) == 1
            and str(final_rows[0]["profitId"])
                == str(old["profitId"])
            and _protection_pair(final_rows[0])
                == (old_tp, old_sl)
        ):

            replacement = dict(
                payload,
                clientOrderId=_client_id(digest, 1)
            )

            try:

                new_id = str(client.post_json(
                    "/entrust/create-profit",
                    replacement
                ))

                receipt["replacement"] = new_id

                for attempt in range(10):

                    refreshed = _profit_rows(
                        client, market, direction
                    )

                    found = next(
                        (
                            row for row in refreshed
                            if str(row["profitId"]) == new_id
                            and row.get("closeType") == "ALL"
                            and _protection_pair(row)
                            == (expected_tp, expected_sl)
                        ),
                        None,
                    )

                    if found:

                        if new_id != str(old["profitId"]):

                            client.post_json(
                                "/entrust/cancel-profit-stop",
                                {
                                    "profitId": str(
                                        old["profitId"]
                                    )
                                }
                            )

                        break

                    time.sleep(0.6)

            except BitbaseAPIError as exc:

                receipt["replacement_error"] = exc.code

            verified, final_rows = _verify_protection(
                client, market, direction,
                expected_tp, expected_sl
            )

    result = CanonicalPositionActionResult(
        operation=operation,
        symbol=str(request["symbol"]),
        verified=verified,

        price=_fmt(price),

        removed=verified and price == 0,

        status=(
            "success" if verified else "unknown"
        ),

        current_side=direction.lower(),

        exchange_order_id=(
            str(final_rows[0]["profitId"])
            if verified and len(final_rows) == 1
            else None
        ),

        message=(
            None if verified
            else "Review current TP/SL configuration."
        ),
    )

    record["receipt"] = receipt

    _finish_operation(
        path, record, result,
        unresolved=not verified
    )

    if verified:

        return make_success(
            operation, name, account,
            position_action=result,
            data={
                "verified_tp": _fmt(expected_tp),
                "verified_sl": _fmt(expected_sl),
            },
        )

    return make_failure(
        operation, name, account,
        "BITBASE_PROTECTION_NOT_VERIFIED",
        "Native protection could not be fully verified.",
        position_action=result,
        data={"receipt": receipt},
    )





# =====================================================
# Unified public LocalDex agent interface
# =====================================================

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


def finalize_ladder_plan(plan, request):

    routed = dict(request, exchange=name)

    tif = str(
        request.get("time_in_force") or "GTC"
    ).upper()

    if tif not in {"GTC", "GTX"}:
        raise ValueError(
            "BITBASE_INVALID_LADDER_TIME_IN_FORCE"
        )

    finalized = dict(plan)

    finalized["_bitbase_plan_id"] = uuid.uuid4().hex

    finalized["_bitbase_time_in_force"] = tif

    finalized = seal_confirmed_futures_plan(
        finalized, routed
    )

    prices, sizes = confirmed_futures_children(
        finalized, routed,
        finalized["instrument"]
    )

    _validate_children(
        prices, sizes,
        finalized["instrument"]
    )

    return finalized


def execute(request):

    operation = str(
        request.get("operation") or ""
    ).lower()

    account = str(
        request.get("account") or ""
    ).lower()

    write_operations = {
        "ladder",
        "new_order",
        "market_order",
        "cancel_orders",
        "cancel_order_group",
        "close_position",
        "set_tp",
        "set_sl",
    }

    if operation not in write_operations:
        return _execute_readonly(request)

    try:

        if request.get("dry_run", False) is not False:
            return make_failure(
                operation, name, account,
                "DRY_RUN_UNSUPPORTED",
                "Simulation is unsupported.",
            )

        if operation == "ladder":
            return _execute_ladder(account, request)

        with _client(account) as client:

            with _execution_lock(
                _account_scope(client)
                + "-account.lock"
            ):

                if operation in {
                    "new_order", "market_order"
                }:

                    return _execute_single(
                        client,
                        account,
                        operation,
                        request
                    )

                if operation in {
                    "cancel_orders",
                    "cancel_order_group",
                }:

                    return _execute_cancel_group(
                        client,
                        account,
                        operation,
                        request
                    )

                if operation == "close_position":

                    return _execute_close(
                        client, account, request
                    )

                return _execute_protection(
                    client,
                    account,
                    operation,
                    request
                )

    except BitbaseAPIError as exc:

        return make_failure(
            operation, name, account,
            "BITBASE_API_ERROR",
            str(exc),
        )

    except Exception as exc:

        message = str(exc)

        return make_failure(
            operation, name, account,
            "BITBASE_REQUEST_ERROR",
            (
                message
                if message.startswith(
                    (
                        "BITBASE_",
                        "INVALID_",
                        "MISSING_",
                        "CONFIRMED_",
                    )
                ) and len(message) < 200
                else type(exc).__name__
            ),
        )
