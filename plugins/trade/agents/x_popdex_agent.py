"""PopDEX mainnet perpetual futures adapter: canonical read and ladder planning.

The order contract write layer is intentionally not exposed until its enum and
receipt specifications have been checked. The private key is never transmitted.
"""
from __future__ import annotations

from plugins.trade.canonical import native_funding_text

from collections import defaultdict
from decimal import Decimal, ROUND_DOWN
import json
import re
import subprocess
import uuid
from urllib.parse import urlencode

from dotenv import dotenv_values
from eth_account import Account
from paths import env_file
from ..canonical import (
    CanonicalInstrument, CanonicalMarketPrice, CanonicalOrderGroup,
    CanonicalPortfolioSummary, CanonicalPosition, make_failure, make_success,
    normalize_balance,
)
from ..ladder_math import (
    confirmed_futures_children, prepare_futures_ladder_plan,
    seal_confirmed_futures_plan,
)

name = "popdex"
BASE = "https://api.popdex.xyz"
CHAIN_ID = 2184
MAX_OPEN_ORDERS = 500
MAX_LADDER_ORDERS = 500
ENV_FILE = env_file()
CREDENTIAL_PATTERN = re.compile(r"^POPDEX_([A-Z][A-Z0-9_]*)_(WALLET|PRIVATEKEY)$")
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}\Z")
ORDER_ID = re.compile(r"[0-9]+\Z")


class PopdexError(RuntimeError):
    """Sanitized integration error; avoid embedding URLs or API bodies."""


def _d(value):
    number = Decimal(str(value))
    if not number.is_finite():
        raise PopdexError("POPDEX_INVALID_DECIMAL")
    return number


def _fmt(value):
    return format(_d(value), "f")


def _optional_decimal(value):
    return None if value in (None, "") else _d(value)


def _optional_fmt(value):
    number = _optional_decimal(value)
    return None if number is None else _fmt(number)


def _floor(value, step):
    return (_d(value) / _d(step)).to_integral_value(rounding=ROUND_DOWN) * _d(step)


def _list(value):
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise PopdexError("POPDEX_INVALID_LIST_RESPONSE")
    return value


def _dict(value):
    if not isinstance(value, dict):
        raise PopdexError("POPDEX_INVALID_OBJECT_RESPONSE")
    return value


def credential_map():
    accounts = {}
    for key, value in dotenv_values(ENV_FILE, interpolate=False).items():
        match = CREDENTIAL_PATTERN.fullmatch(key)
        if match and value:
            alias, field = match.groups()
            accounts.setdefault(alias.lower(), {})[field.lower()] = value.strip()
    return {alias: values for alias, values in accounts.items()
            if {"wallet", "privatekey"} <= values.keys()}


def list_accounts():
    return sorted(credential_map())


def _http(path, *, query=None, payload=None):
    # The exchange's documented curl transport was verified from the development VPS.
    # Payload is passed through stdin, not command-line arguments. No retries.
    if not path.startswith("/api/v1/"):
        raise PopdexError("POPDEX_INVALID_PATH")
    url = BASE + path
    if query:
        url += "?" + urlencode(query)
    args = ["curl", "--silent", "--show-error", "--connect-timeout", "10",
            "--max-time", "20", "--write-out", "\n%{http_code}"]
    body = None
    if payload is not None:
        args += ["-H", "Content-Type: application/json", "--data-binary", "@-"]
        body = json.dumps(payload, separators=(",", ":"))
    args.append(url)
    try:
        response = subprocess.run(args, input=body, capture_output=True, text=True,
                                  timeout=25, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PopdexError("POPDEX_TRANSPORT_FAILURE") from exc
    if response.returncode:
        raise PopdexError("POPDEX_TRANSPORT_FAILURE")
    data, separator, status = response.stdout.rpartition("\n")
    if not separator or not re.fullmatch(r"[0-9]{3}", status):
        raise PopdexError("POPDEX_INVALID_HTTP_RESPONSE")
    if status != "200":
        raise PopdexError("HTTP_" + status)
    try:
        return _dict(json.loads(data))
    except (ValueError, TypeError) as exc:
        raise PopdexError("POPDEX_INVALID_JSON") from exc



def _ticker_matches_market(row, market):
    symbol = str(row.get("symbol") or "").upper()
    symbol_id = str(row.get("symbolId") or "")
    category = str(row.get("category") or "").lower()

    if symbol and symbol != str(market["symbol"]).upper():
        return False

    if symbol_id and symbol_id != str(market["symbolId"]):
        return False

    if category and category != "futures":
        return False

    return bool(symbol or symbol_id)


class PopdexClient:
    def __init__(self, account):
        self.account = str(account).lower()
        values = credential_map().get(self.account)
        if not values:
            raise PopdexError("POPDEX_ACCOUNT_NOT_CONFIGURED")
        if not ADDRESS.fullmatch(values["wallet"]):
            raise PopdexError("POPDEX_INVALID_WALLET")
        self.wallet = values["wallet"]
        try:
            self.signer = Account.from_key(values["privatekey"])
        except Exception as exc:
            raise PopdexError("POPDEX_INVALID_AGENT_KEY") from exc
        if self.signer.address.lower() == self.wallet.lower():
            raise PopdexError("POPDEX_MAIN_WALLET_KEY_NOT_ALLOWED")
        self._markets = None
        self._tickers = {}

    def get(self, path, query=None):
        result = _http(path, query=query)
        if str(result.get("code")) != "200":
            code = str(result.get("code", "UNKNOWN"))
            raise PopdexError("POPDEX_API_" + (code if code.isdigit() else "UNKNOWN"))
        if "data" not in result:
            raise PopdexError("POPDEX_MISSING_DATA")
        return result["data"]

    def account_get(self, endpoint, query=None):
        allowed = {"agents", "overview", "positions", "orders", "plan-orders",
                   "settings/position-mode", "settings/futures-leverage"}
        if endpoint not in allowed:
            raise PopdexError("POPDEX_INVALID_ACCOUNT_ENDPOINT")
        return self.get(f"/api/v1/account/{self.wallet}/{endpoint}", query)

    def rpc_read(self, method, params=None):
        if method not in {"eth_chainId", "eth_gasPrice", "eth_getTransactionReceipt", "eth_estimateGas", "core_getTransactionFailure"}:
            raise PopdexError("POPDEX_UNSUPPORTED_RPC_READ")
        result = _http("/api/v1/web3/rpc", payload={"jsonrpc": "2.0", "id": 1,
                       "method": method, "params": params or []})
        if "error" in result or "result" not in result:
            raise PopdexError("POPDEX_RPC_READ_FAILED")
        return result["result"]

    def verify_agent(self):
        chain = self.rpc_read("eth_chainId")
        if not isinstance(chain, str) or int(chain, 16) != CHAIN_ID:
            raise PopdexError("POPDEX_WRONG_NETWORK")
        rows = _list(self.account_get("agents"))
        matched = [row for row in rows
                   if str(row.get("agent", "")).lower() == self.signer.address.lower()]
        if len(matched) != 1:
            raise PopdexError("POPDEX_AGENT_NOT_AUTHORIZED")
        row = matched[0]
        if str(row.get("agentType")) != "0" or row.get("isExpired") is not False:
            raise PopdexError("POPDEX_AGENT_NOT_ACTIVE_TRADE_KEY")
        return row

    def markets(self):
        if self._markets is None:
            rows = _list(self.get("/api/v1/config/symbols", {"category": "Futures"}))
            self._markets = [row for row in rows if row.get("category") == "Futures"]
            if not self._markets:
                raise PopdexError("POPDEX_NO_FUTURES_MARKETS")
            ids = [str(row["symbolId"]) for row in self._markets]
            if len(set(ids)) != len(ids):
                raise PopdexError("POPDEX_DUPLICATE_MARKET_ID")
        return self._markets

    def ticker(self, market):
        symbol = market["symbol"]
        if symbol not in self._tickers:
            rows = _list(self.get("/api/v1/market/tickers",
                                  {"category": "Futures", "symbol": symbol, "limit": 100}))
            exact = [
                row for row in rows
                if _ticker_matches_market(row, market)
            ]
            if len(exact) != 1:
                raise PopdexError("POPDEX_TICKER_NOT_FOUND")
            self._tickers[symbol] = exact[0]
        return self._tickers[symbol]

    def overview(self):
        return _dict(self.account_get("overview"))

    def positions(self):
        return [row for row in _list(self.account_get("positions"))
                if row.get("category") == "Futures" and _d(row["holdQty"]) != 0]

    def active_orders(self):
        # Do not filter by product here; the venue cap includes all categories.
        regular = [dict(row, _conditional=False) for row in _list(self.account_get("orders"))]
        conditional = [dict(row, _conditional=True) for row in _list(self.account_get("plan-orders"))]
        return regular + conditional


def _requested_symbol(request):
    value = (request.get("requested_symbol") or request.get("symbol")
             or request.get("native_symbol") or request.get("query"))
    if not value:
        raise ValueError("MISSING_SYMBOL")
    return str(value)


def _market(client, symbol):
    query = str(symbol).strip().upper()
    normalized = re.sub(r"[-/]", "", query)
    if normalized.endswith(".P"):
        normalized = normalized[:-2]
    if normalized.endswith("PERP"):
        normalized = normalized[:-4]
    exact = [market for market in client.markets()
             if normalized in {str(market["symbolId"]), str(market["symbol"]).upper()}]
    if not exact:
        exact = [market for market in client.markets()
                 if normalized == str(market["baseToken"]).upper()]
    if len(exact) != 1:
        raise PopdexError("POPDEX_MARKET_NOT_FOUND_OR_AMBIGUOUS")
    return exact[0]


def _instrument(market, requested):
    base, quote = str(market["baseToken"]), str(market["quoteToken"])
    return CanonicalInstrument(
        requested_symbol=str(requested), symbol=base, display_symbol=base,
        display_name=f"{base}/{quote}", native_symbol=market["symbol"],
        base=base, quote=quote, market_type="perp",
        price_increment=_fmt(market["tickSize"]), size_increment=_fmt(market["lotSize"]),
        minimum_size=_fmt(market["minQty"]), minimum_notional=_fmt(market["minNotional"]),
    )


def _market_price(client, market, requested):
    row = client.ticker(market)
    change = _optional_decimal(row.get("price24hPcnt"))
    return CanonicalMarketPrice(
        market=market["symbol"], **_instrument(market, requested).to_dict(),
        mark_price=_optional_fmt(row.get("markPrice")),
        oracle_price=_optional_fmt(row.get("indexPrice")),
        price=_optional_fmt(row.get("lastPrice")),
        volume_24h_base=_optional_fmt(row.get("volume24h")),
        volume_24h_quote=_optional_fmt(row.get("turnover24h")),
        change_24h_pct=None if change is None else _fmt(change * 100),
    )


def _balance(client, account):
    row = client.overview()
    positions = client.positions()
    equity, margin = _d(row["accountEquity"]), _d(row["initialMargin"])
    rates = {str(b["token"]): _d(b["usdExchangeRate"]) for b in _list(row.get("balances", []))
             if b.get("token") and b.get("usdExchangeRate") not in (None, "")}
    position_value = Decimal(0)
    complete = True
    for p in positions:
        token = str(p.get("settleToken", ""))
        rate = Decimal(1) if token == "USD" else rates.get(token)
        if rate is None or p.get("markPrice") in (None, ""):
            complete = False
            continue
        position_value += abs(_d(p["holdQty"])) * _d(p["markPrice"]) * rate
    return make_success("balance", name, account,
        balance=normalize_balance(equity, "USD"),
        portfolio_summary=CanonicalPortfolioSummary(
            account_value=normalize_balance(equity, "USD").value,
            withdrawable=None, margin_used=normalize_balance(margin, "USD").value,
            total_position_value=(normalize_balance(position_value, "USD").value if complete else None),
            unit="USD"),
        data={"equity": _fmt(equity), "available_balance": _fmt(row["availableMargin"]),
              "total_collateral": _optional_fmt(row.get("totalCollateral")),
              "initial_margin_requirement": _fmt(margin), "chain_id": CHAIN_ID})


def _side(row, field="side"):
    value = str(row[field]).lower()
    if value not in {"buy", "sell", "long", "short"}:
        raise PopdexError("POPDEX_INVALID_SIDE")
    return value


def _positive(value):
    number = _optional_decimal(value)
    return number if number is not None and number > 0 else None


def _tpsl(row):
    raw = row.get("tpsl")
    if not isinstance(raw, dict):
        return None, None
    return _positive(raw.get("takeProfitPrice")), _positive(raw.get("stopLossPrice"))


def _reduce_only(row):
    field = "isReduceOnly" if row["_conditional"] else "reduceOnly"
    value = row.get(field, False)
    if not isinstance(value, bool):
        raise PopdexError("POPDEX_INVALID_REDUCE_ONLY_FLAG")
    return value



def _popdex_margin_mode(row):

    value = str(
        row.get("marginMode") or ""
    ).strip().lower()

    if value in {"", "none", "cross"}:
        return "cross"

    if value == "isolated":
        return "isolated"

    return "unknown"


def _positions(client, orders=None):
    rows = client.positions()
    if not rows:
        return []
    if orders is None:
        orders = client.active_orders()
    overview = client.overview()
    rates = {str(row["token"]): _d(row["usdExchangeRate"])
             for row in _list(overview.get("balances", []))
             if row.get("token") and row.get("usdExchangeRate") not in (None, "")}
    by_id = {str(m["symbolId"]): m for m in client.markets()}
    result = []
    for row in rows:
        market = by_id[str(row["symbolId"])]
        side = _side(row, "positionSide")
        if side not in {"long", "short"}:
            raise PopdexError("POPDEX_INVALID_POSITION_SIDE")
        tp, sl = [], []
        closing_side = "sell" if side == "long" else "buy"
        for order in orders:
            if (not order["_conditional"] or order.get("category") != "Futures"
                    or str(order.get("symbolId")) != str(row["symbolId"])
                    or str(order.get("orderType", "")).lower() != "tpsl"
                    or _side(order) != closing_side
                    or _popdex_margin_mode(order) != _popdex_margin_mode(row)):
                continue
            if order.get("positionId") not in (None, "", "0"):
                if str(order["positionId"]) != str(row["id"]):
                    continue
            elif str(order.get("positionSide", "")).lower() not in {"none", "", side}:
                continue
            t, s = _tpsl(order)
            if t is not None:
                tp.append(t)
            if s is not None:
                sl.append(s)
        pnl = _d(row["unPnl"])
        token = str(row.get("settleToken") or market.get("settlementToken") or "")
        rate = Decimal(1) if token == "USD" else rates.get(token)
        result.append(CanonicalPosition(
            funding_amount=native_funding_text(row.get("fundingFee")),
            funding_currency=(token or None) if row.get("fundingFee") not in (None, "") else None,
            symbol=market["baseToken"], exchange_instrument=market["symbol"], side=side,
            size=_fmt(abs(_d(row["holdQty"]))), entry_price=_fmt(row["avgOpenPrice"]),
            mark=_optional_fmt(row.get("markPrice")), pnl=_fmt(pnl),
            pnl_usd=None if rate is None else _fmt(pnl * rate),
            tp=_fmt(tp[0]) if tp and len(set(tp)) == 1 else None,
            sl=_fmt(sl[0]) if sl and len(set(sl)) == 1 else None,
            tp_count=len(tp), sl_count=len(sl),
        ))
    return result


def _classify(row):
    if not row["_conditional"]:
        kind = str(row.get("type", "")).lower()
        return ("entry_limit", "LIMIT") if kind == "limit" and not _reduce_only(row) else ("other", kind.upper() or "ORDER")
    if str(row.get("orderType", "")).lower() == "tpsl":
        tp, sl = _tpsl(row)
        if tp is not None and sl is None:
            return "take_profit", "TP"
        if sl is not None and tp is None:
            return "stop_loss", "SL"
        return "other", "TPSL"
    return "trigger", "TRIGGER"


def _group_prices(row):
    if not row["_conditional"]:
        return _positive(row.get("price")), None
    kind = str(row.get("orderType", "")).lower()
    if kind == "tpsl":
        tp, sl = _tpsl(row)
        # A combined protective order has two triggers; never invent a single price.
        return None, (tp or sl) if (tp is None or sl is None) else None
    plan = row.get("plan") or {}
    return _positive(plan.get("executePrice")), _positive(plan.get("triggerPrice"))


def _groups(client, orders):
    market_by_id = {str(m["symbolId"]): m for m in client.markets()}
    grouped = defaultdict(list)
    for row in orders:
        if row.get("category") != "Futures":
            continue
        market_id = str(row["symbolId"])
        if market_id not in market_by_id:
            raise PopdexError("POPDEX_UNKNOWN_ORDER_MARKET")
        classification, label = _classify(row)
        grouped[(market_id, _side(row), classification, label, _reduce_only(row), row["_conditional"])].append(row)
    result = []
    for (mid, side, classification, label, reducing, conditional), rows in grouped.items():
        market = market_by_id[mid]
        quantities = [_d(row["qty"] if conditional else row["remainingQty"]) for row in rows]
        if any(q < 0 for q in quantities):
            raise PopdexError("POPDEX_INVALID_ORDER_SIZE")
        prices, triggers = zip(*[_group_prices(row) for row in rows])
        valid_prices = [p for p in prices if p is not None]
        valid_triggers = [p for p in triggers if p is not None]
        total = sum(quantities, Decimal(0))
        vwap = sum((p*q for p,q in zip(prices, quantities)), Decimal(0))/total if total > 0 and len(valid_prices) == len(rows) else None
        ids = [str(row["orderId"]) for row in rows]
        if len(set(ids)) != len(ids) or not all(ORDER_ID.fullmatch(i) for i in ids):
            raise PopdexError("POPDEX_INVALID_ORDER_ID")
        result.append(CanonicalOrderGroup(
            symbol=market["baseToken"], side=side, exchange_instrument=market["symbol"],
            order_count=len(rows), total_size=_fmt(total), vwap=None if vwap is None else _fmt(vwap),
            min_price=_fmt(min(valid_prices)) if valid_prices else None,
            max_price=_fmt(max(valid_prices)) if valid_prices else None,
            classification=classification, display_type=label, reduce_only=reducing,
            trigger_price=_fmt(valid_triggers[0]) if len(valid_triggers)==len(rows) and len(set(valid_triggers))==1 else None,
            limit_price=_fmt(valid_prices[0]) if len(valid_prices)==len(rows) and len(set(valid_prices))==1 else None,
            order_ids=ids,
        ))
    return sorted(result, key=lambda group: (group.symbol, group.side, group.classification))


def _constraint_snapshot(client, account, request):
    side = str(request.get("side", "")).lower()
    if side not in {"buy", "sell"}:
        raise ValueError("INVALID_SIDE")
    market = _market(client, _requested_symbol(request))
    if market.get("status") != "Trading":
        raise PopdexError("POPDEX_MARKET_DISABLED")
    row = client.ticker(market)
    tick, lot = _d(market["tickSize"]), _d(market["lotSize"])
    min_qty, max_qty = _d(market["minQty"]), _d(market["maxQty"])
    min_notional, max_notional = _d(market["minNotional"]), _d(market["maxNotional"])
    if min(tick, lot, min_qty, max_qty, min_notional, max_notional) <= 0 or min_qty > max_qty or min_notional > max_notional:
        raise PopdexError("POPDEX_INVALID_MARKET_CONSTRAINTS")
    mark = _positive(row.get("markPrice"))
    bid = _positive(row.get("bid1Price"))
    ask = _positive(row.get("ask1Price"))
    if mark is None or bid is None or ask is None:
        raise PopdexError("POPDEX_EMPTY_ORDERBOOK")
    prices = [_d(request[k]) for k in ("start_price", "end_price") if request.get(k) is not None]
    if any(p <= 0 for p in prices):
        raise ValueError("INVALID_PRICE")
    reference = max(prices or [mark])
    current = len(client.active_orders())
    available = max(0, MAX_OPEN_ORDERS-current)
    if available == 0:
        raise PopdexError("POPDEX_OPEN_ORDER_CAP_REACHED")
    maximum_size = min(max_qty, _floor(max_notional/reference, lot))
    if maximum_size < min_qty:
        raise PopdexError("POPDEX_NO_FEASIBLE_ORDER_SIZE")
    return {
        "symbol": market["symbol"], "account": account, "market_id": int(market["symbolId"]),
        "contract_size": "1", "price_increment": _fmt(tick), "size_increment": _fmt(lot),
        "minimum_size": _fmt(min_qty), "minimum_notional": _fmt(min_notional),
        "maximum_notional": _fmt(max_notional), "maximum_size": _fmt(maximum_size),
        "minimum_limit_price": _fmt(tick), "maximum_limit_price": _fmt(_floor(max_notional/min_qty,tick)),
        "maximum_size_reference_price": _fmt(reference), "minimum_orders": 1,
        "maximum_orders": min(MAX_LADDER_ORDERS, available),
        "max_open_orders": MAX_OPEN_ORDERS, "current_open_orders": current,
        "mark_price": _fmt(mark), "index_price": _optional_fmt(row.get("indexPrice")),
        "best_bid": _fmt(bid), "best_ask": _fmt(ask),
        "price_rounding": "nearest", "single_order": "midpoint", "allow_duplicate_prices": True,
        "maximum_batch_orders": 1, "network": "POPDEX_MAINNET", "chain_id": CHAIN_ID,
        "default_leverage": str(
            _target_leverage(client, market)
        ),
        "maximum_leverage": str(
            _maximum_leverage(client, market)
        ),
        "requested_default_leverage": str(DEFAULT_LEVERAGE),
        "exchange_default_leverage": _optional_fmt(market.get("defaultLeverage")),
        "allow_margin_mode": market.get("allowMarginMode"),
        # Do not interpret ratio direction until the exchange's rule is verified.
        "buy_limit_price_ratio": _optional_fmt(market.get("buyLimitPriceRatio")),
        "sell_limit_price_ratio": _optional_fmt(market.get("sellLimitPriceRatio")),
    }


def ladder_constraints(request):
    account = str(request["account"]).lower()
    return _constraint_snapshot(PopdexClient(account), account, request)


def _validate_children(prices, sizes, constraints):
    if not prices or len(prices) != len(sizes) or len(prices) > int(constraints["maximum_orders"]):
        raise PopdexError("POPDEX_INVALID_CHILD_COUNT")
    tick, lot = _d(constraints["price_increment"]), _d(constraints["size_increment"])
    min_size, max_size = _d(constraints["minimum_size"]), _d(constraints["maximum_size"])
    min_notional, max_notional = _d(constraints["minimum_notional"]), _d(constraints["maximum_notional"])
    for raw_price, raw_size in zip(prices, sizes, strict=True):
        price, size = _d(raw_price), _d(raw_size)
        if price <= 0 or size < min_size or size > max_size or price % tick or size % lot:
            raise PopdexError("POPDEX_INVALID_CHILD_INCREMENT_OR_SIZE")
        if not min_notional <= price*size <= max_notional:
            raise PopdexError("POPDEX_INVALID_CHILD_NOTIONAL")


def finalize_ladder_plan(plan, request):
    routed = dict(request, exchange=name)
    tif = str(request.get("time_in_force") or "GTC").upper()
    if tif not in {"GTC", "GTX"}:
        raise PopdexError("POPDEX_INVALID_LADDER_TIF")
    finalized = dict(plan, _popdex_plan_id=uuid.uuid4().hex, _popdex_time_in_force=tif)
    finalized = seal_confirmed_futures_plan(finalized, routed)
    prices, sizes = confirmed_futures_children(finalized, routed, finalized["instrument"])
    _validate_children(prices, sizes, finalized["instrument"])
    return finalized


def _plan_ladder(request):
    routed = dict(request, exchange=name)
    return finalize_ladder_plan(prepare_futures_ladder_plan(routed, ladder_constraints(routed)), routed)



# Phase 4A: native ABI encoding.
# No transaction broadcasting.

DEFAULT_LEVERAGE = 20

_ORDER_CONTRACT = "0x0000000000000000000000000000000000001000"
_USER_CONFIG_CONTRACT = "0x0000000000000000000000000000000000001009"

_ZERO_ADDRESS = "0x" + "0" * 40
_ZERO_BYTES32 = bytes(32)

_FUTURES = 2
_CROSS = 1

_POSITION_SIDES = {
    "none": 0,
    "long": 1,
    "short": 2,
}

_ORDER_SIDES = {
    "buy": 0,
    "sell": 1,
}

_TIF = {
    "DEFAULT": 0,
    "GTC": 1,
    "IOC": 2,
    "FOK": 3,
    "GTX": 4,
    "POSTONLY": 4,
}

_ORDER_TYPES = (
    "address",
    "bytes32",
    "uint16",
    "bytes32",
    "uint256",
    "uint256",
    "uint256",
    "address",
    "uint256",
)

_LEVERAGE_TYPES = (
    "address",
    "(uint8,uint16,address,uint8)",
)


def _native_uint(value, bits):
    if not re.fullmatch(r"[0-9]+", str(value)):
        raise PopdexError("POPDEX_INVALID_UNSIGNED_INTEGER")
    number = int(value)
    if not 0 <= number < 2 ** bits:
        raise PopdexError("POPDEX_UNSIGNED_INTEGER_OVERFLOW")
    return number


def _native_u18(value):
    from decimal import localcontext

    with localcontext() as ctx:
        ctx.prec = max(90, len(str(value)) + 25)
        number = _d(value) * Decimal(10) ** 18

        if (
            number != number.to_integral_value()
            or number < 0
            or number >= 2 ** 256
        ):
            raise PopdexError("POPDEX_INVALID_FIXED_POINT")

        return int(number)


def _native_address(value):
    if not ADDRESS.fullmatch(str(value)):
        raise PopdexError("POPDEX_INVALID_NATIVE_ADDRESS")

    return str(value).lower()


def _native_client_oid(value):
    if not re.fullmatch(r"[A-Za-z0-9-]{1,32}", str(value)):
        raise PopdexError("POPDEX_INVALID_CLIENT_ORDER_ID")

    return str(value).encode("ascii").ljust(32, b"\0")


def _native_calldata(function, types, args):
    from eth_abi import encode
    from eth_utils import keccak

    signature = function + "(" + ",".join(types) + ")"

    return "0x" + (
        keccak(text=signature)[:4]
        + encode(types, args)
    ).hex()


def _native_order_call(
    wallet,
    market_id,
    client_oid,
    *,
    side,
    quantity,
    price=0,
    market_order=False,
    time_in_force="GTC",
    reduce_only=False,
    position_side="none",
    slippage=0,
):
    side = str(side).lower()
    direction = str(position_side).lower()
    tif = str(time_in_force).upper()

    if (
        side not in _ORDER_SIDES
        or direction not in _POSITION_SIDES
        or tif not in _TIF
    ):
        raise PopdexError("POPDEX_INVALID_NATIVE_FLAGS")

    if type(market_order) is not bool or type(reduce_only) is not bool:
        raise PopdexError("POPDEX_INVALID_NATIVE_FLAGS")

    p, q, slip = map(
        _native_u18,
        (price, quantity, slippage),
    )

    if (
        q <= 0
        or (
            market_order
            and (p != 0 or slip <= 0 or slip > 10**18)
        )
        or (not market_order and p <= 0)
    ):
        raise PopdexError("POPDEX_INVALID_NATIVE_ORDER")

    if market_order and tif != "GTC":
        raise PopdexError("POPDEX_INVALID_MARKET_TIF")

    flags = bytearray(32)

    flags[:10] = bytes((
        _FUTURES,
        int(market_order),
        _ORDER_SIDES[side],
        _TIF[tif],
        0,
        0,
        int(reduce_only),
        _POSITION_SIDES[direction],
        0,
        0,
    ))

    return _ORDER_CONTRACT, _native_calldata(
        "placeOrder",
        _ORDER_TYPES,
        (
            _native_address(wallet),
            _native_client_oid(client_oid),
            _native_uint(market_id, 16),
            bytes(flags),
            p,
            q,
            slip,
            _ZERO_ADDRESS,
            0,
        ),
    )



def _maximum_leverage(client, market):
    symbol = str(market["symbol"]).upper()
    mid = str(market["symbolId"])

    cache = getattr(client, "_popdex_max_leverages", None)

    if not isinstance(cache, dict):
        cache = {}
        client._popdex_max_leverages = cache

    key = (symbol, mid)

    if key not in cache:
        rows = _list(client.get(
            "/api/v1/config/futures-tier",
            {"symbol": symbol},
        ))

        matches = [
            row for row in rows
            if str(row.get("symbol", "")).upper() == symbol
            and str(row.get("symbolId")) == mid
        ]

        if len(matches) != 1:
            raise PopdexError(
                "POPDEX_LEVERAGE_TIERS_NOT_VERIFIED"
            )

        levels = [
            _native_uint(row.get("leverage"), 8)
            for row in _list(matches[0].get("tiers"))
        ]

        if not levels or min(levels) <= 0:
            raise PopdexError("POPDEX_INVALID_LEVERAGE_TIERS")

        cache[key] = max(levels)

    return cache[key]


def _target_leverage(client, market):
    return min(
        DEFAULT_LEVERAGE,
        _maximum_leverage(client, market),
    )


def _native_leverage_call(wallet, market_id, leverage=DEFAULT_LEVERAGE):
    leverage = _native_uint(leverage, 8)
    if not 1 <= leverage <= DEFAULT_LEVERAGE:
        raise PopdexError('POPDEX_INVALID_TARGET_LEVERAGE')
    return (_USER_CONFIG_CONTRACT, _native_calldata('updateLeverage', _LEVERAGE_TYPES, (_native_address(wallet), (leverage, _native_uint(market_id, 16), _ZERO_ADDRESS, _FUTURES))))


def _native_cancel_call(wallet, order_id, *, conditional=False):
    if type(conditional) is not bool:
        raise PopdexError("POPDEX_INVALID_CANCEL_TYPE")

    oid = _native_uint(order_id, 128)

    if oid == 0:
        raise PopdexError("POPDEX_INVALID_ORDER_ID")

    return _ORDER_CONTRACT, _native_calldata(
        "cancelTriggerOrder" if conditional else "cancelOrder",
        ("address", "uint128", "bytes32"),
        (
            _native_address(wallet),
            oid,
            _ZERO_BYTES32,
        ),
    )


def _current_cross_leverage(client, market):
    rows = _list(
        client.account_get(
            "settings/futures-leverage",
            {"symbol": market["symbol"]},
        )
    )

    matches = [
        row for row in rows
        if str(row.get("symbolId")) == str(market["symbolId"])
        and str(row.get("symbol", "")).upper()
        == str(market["symbol"]).upper()
    ]

    if len(matches) != 1:
        raise PopdexError("POPDEX_LEVERAGE_NOT_VERIFIED")

    leverage = _native_uint(
        matches[0].get("leverage"),
        8,
    )

    if not leverage:
        raise PopdexError("POPDEX_LEVERAGE_NOT_VERIFIED")

    return leverage


def _native_leverage_required(client, market):
    target = _target_leverage(client, market)
    current = _current_cross_leverage(client, market)
    if current == target:
        return False
    if current > target and client.positions():
        raise PopdexError('POPDEX_LEVERAGE_REDUCTION_WITH_OPEN_POSITIONS')
    return True



# Phase 4B: native transaction execution.

import hashlib
import fcntl
import os
import time

from contextlib import contextmanager
from paths import journal_path, open_private_lock, atomic_write_text

from ..canonical import (
    CanonicalOrderResult,
    CanonicalLadderResult,
    CanonicalCancelGroupResult,
)

from ..ladder_progress import emit_progress


_NATIVE_WRITES = {
    "new_order",
    "market_order",
    "ladder",
    "cancel_orders",
    "cancel_order_group",
}

_EVENT_TYPES = {
    "OrderCreate": (
        "uint128", "bytes32", "int256",
        "int256", "int256", "uint8",
        "bool", "uint32",
    ),
    "OrderCancel": (
        "uint128", "bytes32", "bool", "uint32",
    ),
    "TriggerOrderCancel": (
        "uint128", "bytes32", "bool", "uint32",
    ),
    "LeverageUpdated": (
        "uint8", "uint16", "address",
        "uint8", "bool", "uint32",
    ),
}


def _native_scope(value):
    return hashlib.sha256(
        str(value).lower().encode()
    ).hexdigest()


def _native_state_path(client):
    return journal_path(
        name,
        _native_scope(client.signer.address)
        + "-native-state.json",
    )


def _native_save(path, value):
    atomic_write_text(
        path,
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
        ),
    )


@contextmanager
def _native_lock(client):
    from pathlib import Path

    paths = sorted({
        str(journal_path(
            name,
            _native_scope(client.wallet) + "-wallet.lock",
        )),
        str(journal_path(
            name,
            _native_scope(client.signer.address) + "-signer.lock",
        )),
    })

    fds = []

    try:
        for path in paths:
            fd = open_private_lock(Path(path))
            fds.append(fd)
            fcntl.flock(fd, fcntl.LOCK_EX)

        yield

    finally:
        for fd in reversed(fds):
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)



def _native_receipt(receipt, expected):
    from eth_abi import decode
    from eth_utils import keccak

    out = {
        "status": "unknown",
        "tx_hash": expected["tx_hash"],
    }

    if (
        not isinstance(receipt, dict)
        or str(receipt.get("transactionHash", "")).lower()
        != expected["tx_hash"]
    ):
        return out

    status = str(receipt.get("status")).lower()

    if status in {"0x0", "0"}:
        return dict(
            out,
            status="rejected",
            error="POPDEX_TRANSACTION_REVERTED",
        )

    if status not in {"0x1", "1"}:
        return out

    event = expected["event"]
    types = _EVENT_TYPES[event]

    indexed = (
        ("address", "uint16")
        if event in {"OrderCreate", "TriggerOrderCreate"}
        else ("address",)
    )

    topic = "0x" + keccak(
        text=event + "(" + ",".join(indexed + types) + ")"
    ).hex()

    matches = []

    for log in receipt.get("logs", []):
        if str(log.get("address", "")).lower() != expected["to"]:
            continue

        topics = [
            str(x).lower()
            for x in log.get("topics", [])
        ]

        if len(topics) != len(indexed) + 1 or topics[0] != topic:
            continue

        if topics[1] != "0x" + expected["wallet"][2:].rjust(64, "0"):
            continue

        try:
            if event in {"OrderCreate", "TriggerOrderCreate"}:
                if int(topics[2], 16) != expected["market_id"]:
                    continue

            values = decode(
                types,
                bytes.fromhex(log["data"][2:]),
            )

            if event == "OrderCreate":
                if values[1] != _native_client_oid(expected["client_oid"]):
                    continue

            if event == "TriggerOrderCreate":
                if (
                    values[1] != 3
                    or values[2] != _native_client_oid(expected["client_oid"])
                ):
                    continue

            if event in {"OrderCancel", "TriggerOrderCancel"}:
                if values[0] != expected["order_id"]:
                    continue

            if event == "LeverageUpdated":
                if values[:4] != (
                    _FUTURES,
                    expected["market_id"],
                    _ZERO_ADDRESS,
                    expected.get("leverage", DEFAULT_LEVERAGE),
                ):
                    continue

            matches.append(values)

        except Exception:
            return out

    if len(matches) != 1:
        return out

    v = matches[0]

    if v[-2] is not True or v[-1] != 0:
        return dict(
            out,
            status="rejected",
            error="POPDEX_EVENT_CODE_" + str(v[-1]),
        )

    if event == "OrderCreate":
        if not v[0] or v[5] not in range(8):
            return out

        status = {
            0: "accepted",
            1: "accepted",
            2: "pending_cancel",
            3: "accepted",
            4: "accepted",
            5: "filled",
            6: "cancelled",
            7: "partially_cancelled",
        }[v[5]]

        return dict(
            out,
            status=status,
            order_id=str(v[0]),
            order_status=v[5],
        )

    if event == "TriggerOrderCreate":
        if not v[0] or v[3] not in {0, 1, 2}:
            return out

        status = {
            0: "accepted",
            1: "triggered",
            2: "cancelled",
        }[v[3]]

        return dict(
            out,
            status=status,
            order_id=str(v[0]),
            order_status=v[3],
        )

    return dict(out, status="accepted")



def _native_sign(client, target, data, nonce, gas, gas_price):
    from eth_utils import to_checksum_address

    signed = client.signer.sign_transaction({
        "chainId": CHAIN_ID,
        "nonce": nonce,
        "to": to_checksum_address(target),
        "data": data,
        "value": 0,
        "gas": gas,
        "gasPrice": gas_price,
    })

    return (
        "0x" + bytes(signed.raw_transaction).hex(),
        "0x" + bytes(signed.hash).hex(),
    )


def _native_poll(client, expected):

    for attempt in range(10):

        receipt = client.rpc_read(
            "eth_getTransactionReceipt",
            [expected["tx_hash"]],
        )

        if receipt is not None:

            report = _native_receipt(
                receipt,
                expected,
            )

            if report.get("error") == "POPDEX_TRANSACTION_REVERTED":

                try:
                    failure = client.rpc_read(
                        "core_getTransactionFailure",
                        [expected["tx_hash"]],
                    )

                    if (
                        isinstance(failure, dict)
                        and isinstance(failure.get("message"), str)
                    ):
                        report["failure_reason"] = (
                            " ".join(
                                failure["message"].split()
                            )[:500]
                        )

                except Exception:
                    pass

            return report

        if attempt < 9:
            time.sleep(0.5)

    return {
        "status": "unknown",
        "tx_hash": expected["tx_hash"],
    }


def _native_check_pending(client):
    path = _native_state_path(client)

    state = (
        json.loads(path.read_text())
        if path.exists()
        else {"nonce": 0}
    )

    pending = state.get("pending")

    if pending:
        report = _native_poll(client, pending)

        if report["status"] != "unknown":
            state["last_report"] = report
            state.pop("pending")
            _native_save(path, state)

            raise PopdexError(
                "POPDEX_PRIOR_TRANSACTION_RESOLVED_REVIEW_BEFORE_RETRY"
            )

        raise PopdexError(
            "POPDEX_PRIOR_TRANSACTION_UNRESOLVED"
        )

    return path, state


def _native_send(client, target, data, event, **match):
    path, state = _native_check_pending(client)

    gas = int(
        client.rpc_read(
            "eth_estimateGas",
            [{
                "from": client.signer.address,
                "to": target,
                "data": data,
            }],
        ),
        16,
    )

    gas_price = int(
        client.rpc_read("eth_gasPrice"),
        16,
    )

    if gas <= 0 or gas > 100_000_000 or gas_price != 0:
        raise PopdexError(
            "POPDEX_UNEXPECTED_GAS_PARAMETERS"
        )

    nonce = max(
        time.time_ns() // 1_000_000,
        int(state["nonce"]) + 1,
    )

    if nonce > time.time_ns() // 1_000_000 + 60_000:
        raise PopdexError(
            "POPDEX_TIMESTAMP_NONCE_CLOCK_MISMATCH"
        )

    raw, tx_hash = _native_sign(
        client,
        target,
        data,
        nonce,
        gas,
        gas_price,
    )

    expected = dict(
        match,
        event=event,
        tx_hash=tx_hash,
        to=target.lower(),
        wallet=client.wallet.lower(),
    )

    # Persist before broadcasting. Never automatically resend.
    state.update(nonce=nonce, pending=expected)
    _native_save(path, state)

    report = {
        "status": "unknown",
        "tx_hash": tx_hash,
    }

    try:
        response = _http(
            "/api/v1/web3/rpc",
            payload={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_sendRawTransaction",
                "params": [raw],
            },
        )

        if str(response.get("result", "")).lower() != tx_hash:
            report["error"] = "POPDEX_BROADCAST_UNVERIFIED"

        report = _native_poll(client, expected)

    except Exception:
        return report

    if report["status"] != "unknown":
        state["last_report"] = report
        state.pop("pending")
        _native_save(path, state)

    return report


def _native_prepare_entry(client, market):
    agent = client.verify_agent()
    if agent.get('isGlobal') is not True:
        raise PopdexError('POPDEX_GLOBAL_TRADE_AGENT_REQUIRED')
    mode = _dict(client.account_get('settings/position-mode')).get('positionMode')
    if mode not in {'Oneway', 'Hedge'}:
        raise PopdexError('POPDEX_POSITION_MODE_UNVERIFIED')
    leverage = _target_leverage(client, market)
    if _native_leverage_required(client, market):
        target, data = _native_leverage_call(client.wallet, market['symbolId'], leverage)
        report = _native_send(client, target, data, 'LeverageUpdated', market_id=int(market['symbolId']), leverage=leverage)
        if report['status'] != 'accepted':
            raise PopdexError('POPDEX_LEVERAGE_UPDATE_UNVERIFIED')
    if _current_cross_leverage(client, market) != leverage:
        raise PopdexError('POPDEX_DEFAULT_LEVERAGE_NOT_VERIFIED')
    return mode


def _native_place(
    client, market, mode, side, qty, price,
    cid, tif, slippage=0,
):
    direction = (
        ("long" if side == "buy" else "short")
        if mode == "Hedge"
        else "none"
    )

    target, data = _native_order_call(
        client.wallet,
        market["symbolId"],
        cid,
        side=side,
        quantity=qty,
        price=price,
        market_order=price == 0,
        time_in_force=tif,
        position_side=direction,
        slippage=slippage,
    )

    report = _native_send(
        client,
        target,
        data,
        "OrderCreate",
        market_id=int(market["symbolId"]),
        client_oid=cid,
    )

    return dict(report, client_order_id=cid)



def _native_ioc_price(
    client, market, side, slippage,
):
    from decimal import ROUND_CEILING

    cache = getattr(client, "_tickers", None)

    if isinstance(cache, dict):
        cache.pop(market["symbol"], None)

    ticker = client.ticker(market)

    best = _positive(
        ticker.get(
            "ask1Price" if side == "buy" else "bid1Price"
        )
    )

    tick = _d(market["tickSize"])
    slip = _d(slippage)

    if (
        best is None
        or tick <= 0
        or not 0 < slip <= Decimal("0.05")
    ):
        raise PopdexError(
            "POPDEX_INVALID_IOC_PRICE_REFERENCE"
        )

    if side == "buy":

        price = _floor(
            best * (1 + slip),
            tick,
        )

        if price < best:
            raise PopdexError(
                "POPDEX_IOC_PRICE_NOT_MARKETABLE"
            )

    elif side == "sell":

        price = (
            best * (1 - slip) / tick
        ).to_integral_value(
            rounding=ROUND_CEILING
        ) * tick

        if price > best:
            raise PopdexError(
                "POPDEX_IOC_PRICE_NOT_MARKETABLE"
            )

    else:
        raise PopdexError("INVALID_SIDE")

    return price


def _native_single(client, account, op, request):
    market = _market(
        client,
        _requested_symbol(request),
    )

    side = str(request.get("side", "")).lower()

    kind = (
        "market" if op == "market_order"
        else str(
            request.get("order_type")
            or request.get("type")
            or "limit"
        ).lower()
    )

    if kind not in {"limit", "market"} or side not in _ORDER_SIDES:
        raise PopdexError(
            "POPDEX_INVALID_ORDER_TYPE_OR_SIDE"
        )

    if request.get(
        "reduce_only",
        request.get("reduceOnly", False),
    ) not in (False, None):
        raise PopdexError(
            "POPDEX_REDUCE_ONLY_NOT_YET_SUPPORTED"
        )

    qty = _d(
        request.get("volume")
        or request.get("size")
        or request.get("quantity")
        or 0
    )

    price = (
        Decimal(0)
        if kind == "market"
        else _d(request["price"])
    )

    snapshot = _constraint_snapshot(
        client,
        account,
        dict(
            request,
            start_price=price if price > 0 else None,
            end_price=None,
        ),
    )

    ref = (
        _d(snapshot["best_ask" if side == "buy" else "best_bid"])
        if kind == "market"
        else price
    )

    if kind == "market":

        if (
            qty < _d(market["minQty"])
            or qty > _d(market["maxQty"])
            or qty % _d(market["lotSize"])
        ):
            raise PopdexError(
                "POPDEX_INVALID_ORDER_SIZE"
            )

        if not (
            _d(market["minNotional"])
            <= qty * ref
            <= _d(market["maxNotional"])
        ):
            raise PopdexError(
                "POPDEX_INVALID_ORDER_NOTIONAL"
            )

    else:
        _validate_children(
            [price],
            [qty],
            snapshot,
        )

    tif = str(
        request.get("time_in_force") or "GTC"
    ).upper()

    if (
        tif not in _TIF
        or (kind == "market" and tif not in {"GTC", "IOC"})
    ):
        raise PopdexError(
            "POPDEX_INVALID_NATIVE_TIF"
        )

    slip = (
        _d(request.get("slippage") or "0.01")
        if kind == "market"
        else Decimal(0)
    )

    if kind == "market" and not 0 < slip <= Decimal("0.05"):
        raise PopdexError(
            "POPDEX_INVALID_MARKET_SLIPPAGE"
        )

    mode = _native_prepare_entry(
        client,
        market,
    )

    native_price = price
    native_tif = tif

    # Mainnet native market orders return error 10402.
    # Use a price-bounded IOC limit for logical market orders.
    if kind == "market":

        native_price = _native_ioc_price(
            client,
            market,
            side,
            slip,
        )

        native_tif = "IOC"

        if not (
            _d(market["minNotional"])
            <= qty * native_price
            <= _d(market["maxNotional"])
        ):
            raise PopdexError(
                "POPDEX_INVALID_IOC_NOTIONAL"
            )

    cid = uuid.uuid4().hex

    report = _native_place(
        client,
        market,
        mode,
        side,
        qty,
        native_price,
        cid,
        native_tif,
        Decimal(0),
    )

    if kind == "market":
        report.update(
            native_order_type="limit",
            native_time_in_force="IOC",
            price_limit=_fmt(native_price),
        )

    ok = report["status"] in {
        "accepted",
        "filled",
    }

    result = CanonicalOrderResult(
        symbol=str(_requested_symbol(request)),
        side=side,
        order_type=kind,
        requested_volume=_fmt(qty),
        requested_price=_fmt(price),
        submitted_volume=_fmt(qty if ok else 0),
        submitted_price=_fmt(native_price),
        verified=ok,
        status=report["status"],
        exchange_order_id=report.get("order_id"),
        client_order_id=cid,
    )

    if ok:
        return make_success(
            op, name, account,
            order=result,
            data={"receipt": report},
        )

    return make_failure(
        op, name, account,
        "POPDEX_ORDER_UNVERIFIED",
        "Inspect receipt before retrying.",
        order=result,
        data={"receipt": report},
    )



def _native_ladder(client, account, request):
    plan = request.get("confirmed_plan")

    if not isinstance(plan, dict):
        raise PopdexError(
            "CONFIRMED_LADDER_PLAN_REQUIRED"
        )

    routed = dict(request, exchange=name)
    snapshot = plan["instrument"]

    prices, sizes = confirmed_futures_children(
        plan,
        routed,
        snapshot,
    )

    digest = str(plan["_confirmation_digest"])

    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise PopdexError(
            "POPDEX_INVALID_CONFIRMATION_DIGEST"
        )

    fresh = _constraint_snapshot(
        client,
        account,
        request,
    )

    for field in (
        "account",
        "symbol",
        "market_id",
        "contract_size",
        "price_increment",
        "size_increment",
        "default_leverage",
    ):
        if str(snapshot.get(field)) != str(fresh.get(field)):
            raise PopdexError(
                "POPDEX_CONFIRMED_INSTRUMENT_CHANGED"
            )

    _validate_children(prices, sizes, fresh)

    market = _market(client, fresh["symbol"])
    side = str(request["side"]).lower()

    tif = str(
        plan.get("_popdex_time_in_force") or "GTC"
    ).upper()

    if (
        tif not in {"GTC", "GTX"}
        or tif != str(
            request.get("time_in_force") or "GTC"
        ).upper()
    ):
        raise PopdexError(
            "POPDEX_CONFIRMED_TIF_MISMATCH"
        )

    path = journal_path(
        name,
        _native_scope(client.wallet) + "-" + digest + ".json",
    )

    if path.exists():
        raise PopdexError(
            "POPDEX_CONFIRMATION_ALREADY_EXECUTED"
        )

    mode = _native_prepare_entry(client, market)

    reports = [
        {
            "client_order_id": hashlib.sha256(
                (digest + ":" + str(i)).encode()
            ).hexdigest()[:32],
            "status": "unsubmitted",
            "price": _fmt(price),
            "size": _fmt(size),
        }
        for i, (price, size) in enumerate(
            zip(prices, sizes, strict=True)
        )
    ]

    record = {
        "operation": "ladder",
        "digest": digest,
        "reports": reports,
    }

    _native_save(path, record)

    for row in reports:
        try:
            row.update(
                _native_place(
                    client,
                    market,
                    mode,
                    side,
                    _d(row["size"]),
                    _d(row["price"]),
                    row["client_order_id"],
                    tif,
                )
            )

        except Exception as exc:
            row.update(
                status="unknown",
                error=type(exc).__name__,
            )

        _native_save(path, record)

        placed = sum(
            r["status"] in {"accepted", "filled"}
            for r in reports
        )

        try:
            emit_progress(
                request.get("on_progress"),
                status="placing",
                placed=placed,
                total=len(reports),
            )

        except Exception:
            pass

        if row["status"] not in {"accepted", "filled"}:
            break

    accepted = [
        r for r in reports
        if r["status"] in {"accepted", "filled"}
    ]

    unknown = sum(
        r["status"] == "unknown"
        for r in reports
    )

    ok = len(accepted) == len(reports)

    result = CanonicalLadderResult(
        symbol=str(request["symbol"]),
        side=side,
        distribution=str(request["distribution"]),

        requested_order_count=len(reports),
        submitted_order_count=len(accepted),

        requested_volume=_fmt(request["total_volume"]),

        submitted_volume=_fmt(
            sum(
                (_d(r["size"]) for r in accepted),
                Decimal(0),
            )
        ),

        batch_count=sum(
            r["status"] != "unsubmitted"
            for r in reports
        ),

        verified=ok,
        partial=not ok and bool(accepted or unknown),

        status=(
            "success" if ok
            else "unknown" if unknown
            else "partial" if accepted
            else "failed"
        ),

        accepted_child_count=len(accepted),

        rejected_child_count=sum(
            r["status"] == "rejected"
            for r in reports
        ),

        uncertain_child_count=unknown,

        not_attempted_child_count=sum(
            r["status"] == "unsubmitted"
            for r in reports
        ),

        child_order_ids=[
            r["order_id"] for r in accepted
        ],

        batches=reports,
        rate_limited=False,
    )

    record["result"] = result.to_dict()
    _native_save(path, record)

    try:
        emit_progress(
            request.get("on_progress"),
            status="complete" if ok else "incomplete",
            placed=len(accepted),
            total=len(reports),
        )

    except Exception:
        pass

    if ok:
        return make_success(
            "ladder", name, account,
            ladder=result,
        )

    return make_failure(
        "ladder", name, account,
        "POPDEX_LADDER_INCOMPLETE",
        "Review individual receipts before retrying.",
        ladder=result,
    )


def _native_cancel_match(row, market, side, kind):
    if (
        str(row.get("category", "")).lower() != "futures"
        or str(row.get("symbolId")) != str(market["symbolId"])
    ):
        return False

    if side != "all" and _side(row) != side:
        return False

    classification, _ = _classify(row)

    if kind == "all":
        return True

    if kind in {"tp", "take_profit", "take_profit_market"}:
        return classification == "take_profit"

    if kind in {"sl", "stop_loss", "stop_market"}:
        return classification == "stop_loss"

    if kind in {"limit", "market"}:
        return (
            not row["_conditional"]
            and str(row.get("type", "")).lower() == kind
        )

    return classification == kind


def _native_cancel_group(client, account, op, request):
    market = _market(
        client,
        _requested_symbol(request),
    )

    side = str(request.get("side", "")).lower()
    kind = str(request.get("order_type", "")).lower()

    if side not in {"buy", "sell", "all"} or kind not in {
        "all",
        "tp",
        "sl",
        "take_profit",
        "stop_loss",
        "take_profit_market",
        "stop_market",
        "entry_limit",
        "trigger",
        "other",
        "limit",
        "market",
    }:
        raise PopdexError(
            "POPDEX_EXACT_CANCEL_SCOPE_REQUIRED"
        )

    active = {}

    for row in client.active_orders():
        if str(row.get("category", "")).lower() != "futures":
            continue

        oid = str(row["orderId"])

        if oid in active:
            raise PopdexError(
                "POPDEX_DUPLICATE_ACTIVE_ORDER_ID"
            )

        active[oid] = row

    selected = request.get("order_ids")

    if selected is not None:
        if not isinstance(selected, (list, tuple)):
            raise PopdexError(
                "POPDEX_INVALID_CANCEL_IDS"
            )

        ids = list(dict.fromkeys(str(x) for x in selected))

        for oid in ids:
            if _native_uint(oid, 128) == 0:
                raise PopdexError("POPDEX_INVALID_ORDER_ID")

            if (
                oid in active
                and not _native_cancel_match(
                    active[oid], market, side, kind
                )
            ):
                raise PopdexError(
                    "POPDEX_CANCEL_SCOPE_MISMATCH"
                )

    else:
        ids = [
            oid for oid, row in active.items()
            if _native_cancel_match(
                row, market, side, kind
            )
        ]

    client.verify_agent()

    reports = []

    for oid in ids:
        if oid not in active:
            reports.append({
                "order_id": oid,
                "status": "absent",
            })
            continue

        conditional = active[oid]["_conditional"]

        target, data = _native_cancel_call(
            client.wallet,
            oid,
            conditional=conditional,
        )

        try:
            report = _native_send(
                client,
                target,
                data,
                "TriggerOrderCancel"
                if conditional
                else "OrderCancel",
                order_id=int(oid),
            )

        except Exception as exc:
            report = {
                "status": "unknown",
                "error": type(exc).__name__,
            }

        reports.append(dict(report, order_id=oid))

        if report["status"] == "unknown":
            break

    try:
        remaining = {
            str(row["orderId"])
            for row in client.active_orders()
        }

        absent = sum(
            oid not in remaining
            for oid in ids
        )

    except Exception:
        absent = 0

    ok = absent == len(ids)

    acknowledged = sum(
        r["status"] == "accepted"
        for r in reports
    )

    result = CanonicalCancelGroupResult(
        symbol=str(_requested_symbol(request)),
        side=side,

        targeted_order_count=len(ids),
        cancelled_order_count=acknowledged,
        confirmed_absent_count=absent,
        remaining_target_count=len(ids) - absent,

        verified=ok,
        partial=not ok and absent > 0,

        status=(
            "success" if ok
            else "partial" if absent
            else "unknown"
        ),

        batch_count=acknowledged,
        batches=reports,

        requested_cancel_count=len(ids),
        verified_cancel_count=absent,

        rate_limited=False,
    )

    if ok:
        return make_success(
            op, name, account,
            cancel_group=result,
        )

    return make_failure(
        op, name, account,
        "POPDEX_CANCEL_INCOMPLETE",
        "Inspect receipts and open orders.",
        cancel_group=result,
    )



def _native_execute(client, account, op, request):
    if request.get("dry_run", False) is not False:
        raise PopdexError("POPDEX_DRY_RUN_UNSUPPORTED")

    with _native_lock(client):

        _native_check_pending(client)

        if op == "close_position":
            return _native_close_position(
                client, account, request
            )

        if op in {"set_tp", "set_sl"}:
            return _native_protection(
                client, account, op, request
            )

        if op == "ladder":
            return _native_ladder(
                client, account, request
            )

        if op in {"cancel_orders", "cancel_order_group"}:
            return _native_cancel_group(
                client, account, op, request
            )

        return _native_single(
            client, account, op, request
        )




# Phase 4C: position management.

from ..canonical import CanonicalPositionActionResult

_NATIVE_WRITES.update({
    "close_position",
    "set_tp",
    "set_sl",
})

_EVENT_TYPES["TriggerOrderCreate"] = (
    "uint128",
    "uint8",
    "bytes32",
    "uint8",
    "bool",
    "uint32",
)

_TPSL_TYPES = (
    "address",
    "bytes32",
    "uint16",
    "bytes32",
    "uint256",
    "uint256",
    "uint256",
    "uint256",
    "uint256",
    "address",
    "uint256",
)


def _native_tpsl_call(
    wallet, mid, cid, side, position_side, tp, sl,
):
    side = str(side).lower()
    direction = str(position_side).lower()

    if side not in _ORDER_SIDES or direction not in _POSITION_SIDES:
        raise PopdexError("POPDEX_INVALID_PROTECTION_SIDE")

    tp, sl = _native_u18(tp), _native_u18(sl)

    if not (tp or sl):
        raise PopdexError("POPDEX_EMPTY_PROTECTION")

    flags = bytearray(32)

    flags[:3] = bytes((
        _FUTURES,
        3,
        _ORDER_SIDES[side],
    ))

    flags[7] = _POSITION_SIDES[direction]
    flags[8] = 0

    # Mark-price triggers, market execution, full position.
    flags[18:23] = bytes((1, 1, 1, 1, 1))

    return _ORDER_CONTRACT, _native_calldata(
        "placeTpslOrder",
        _TPSL_TYPES,
        (
            _native_address(wallet),
            _native_client_oid(cid),
            _native_uint(mid, 16),
            bytes(flags),
            0,
            tp,
            0,
            sl,
            0,
            _ZERO_ADDRESS,
            0,
        ),
    )


def _native_position_direction(value):
    side = str(value or "").lower()

    if side in {"buy", "long"}:
        return "long"

    if side in {"sell", "short"}:
        return "short"

    raise PopdexError("POPDEX_INVALID_POSITION_SIDE")


def _native_target_position(client, market, direction):
    rows = [
        row for row in client.positions()
        if str(row.get("symbolId")) == str(market["symbolId"])
        and str(row.get("positionSide", "")).lower() == direction
    ]

    if len(rows) > 1:
        raise PopdexError("POPDEX_AMBIGUOUS_POSITION")

    if not rows:
        return None

    if str(rows[0].get("marginMode", "")).lower() != "cross":
        raise PopdexError(
            "POPDEX_ISOLATED_POSITION_NOT_SUPPORTED"
        )

    return rows[0]


def _native_position_mode(client, position):
    mode = _dict(
        client.account_get("settings/position-mode")
    ).get("positionMode")

    if mode not in {"Oneway", "Hedge"}:
        raise PopdexError("POPDEX_POSITION_MODE_UNVERIFIED")

    if position.get("positionMode") not in (None, "", mode):
        raise PopdexError("POPDEX_POSITION_MODE_MISMATCH")

    return mode



def _native_close_position(client, account, request):
    market = _market(
        client,
        _requested_symbol(request),
    )

    direction = _native_position_direction(
        request.get("side")
    )

    position = _native_target_position(
        client, market, direction
    )

    if position is None:
        raise PopdexError(
            "POPDEX_POSITION_NOT_FOUND"
        )

    qty = abs(_d(position["holdQty"]))

    expected = request.get(
        "expected_position_size"
    )

    if expected is not None and _d(expected) != qty:
        raise PopdexError(
            "POPDEX_POSITION_SIZE_CHANGED"
        )

    if qty <= 0 or qty % _d(market["lotSize"]):
        raise PopdexError(
            "POPDEX_INVALID_CLOSE_SIZE"
        )

    slip = _d(
        request.get("slippage") or "0.01"
    )

    if not 0 < slip <= Decimal("0.05"):
        raise PopdexError(
            "POPDEX_INVALID_MARKET_SLIPPAGE"
        )

    mode = _native_position_mode(
        client,
        position,
    )

    client.verify_agent()

    cid = uuid.uuid4().hex

    close_side = (
        "sell" if direction == "long" else "buy"
    )

    price_limit = _native_ioc_price(
        client,
        market,
        close_side,
        slip,
    )

    target, data = _native_order_call(
        client.wallet,
        market["symbolId"],
        cid,
        side=close_side,
        quantity=qty,
        price=price_limit,
        market_order=False,
        time_in_force="IOC",
        reduce_only=True,
        position_side=direction if mode == "Hedge" else "none",
        slippage=0,
    )

    report = _native_send(
        client,
        target,
        data,
        "OrderCreate",
        market_id=int(market["symbolId"]),
        client_oid=cid,
    )

    report.update(
        native_order_type="limit",
        native_time_in_force="IOC",
        price_limit=_fmt(price_limit),
    )

    remaining = None

    for attempt in range(5):

        try:
            row = _native_target_position(
                client, market, direction
            )

            remaining = (
                abs(_d(row["holdQty"]))
                if row else Decimal(0)
            )

            if row and str(row["id"]) != str(position["id"]):
                remaining = None
                break

            if remaining == 0:
                break

        except Exception:
            remaining = None
            break

        if attempt < 4:
            time.sleep(0.5)

    ok = (
        remaining == 0
        and report["status"] in {"accepted", "filled"}
    )

    result = CanonicalPositionActionResult(
        operation="close_position",
        symbol=str(_requested_symbol(request)),
        verified=ok,

        status=(
            "success" if ok
            else "partial"
            if remaining is not None and 0 < remaining < qty
            else "unknown"
        ),

        current_side=direction,

        current_size=(
            None if remaining is None
            else _fmt(remaining)
        ),

        exchange_order_id=report.get("order_id"),
    )

    if ok:
        return make_success(
            "close_position", name, account,
            position_action=result,
            data={"receipt": report},
        )

    return make_failure(
        "close_position", name, account,
        "POPDEX_CLOSE_INCOMPLETE",
        "Check the live position and receipt before retrying.",
        position_action=result,
        data={"receipt": report},
    )



def _native_protection_rows(
    client, market, direction, position,
):
    rows = []

    for row in client.active_orders():

        if not row["_conditional"]:
            continue

        if str(row.get("category", "")).lower() != "futures":
            continue

        if str(row.get("symbolId")) != str(market["symbolId"]):
            continue

        if str(row.get("orderType", "")).lower() != "tpsl":
            continue

        if _side(row) != ("sell" if direction == "long" else "buy"):
            continue

        if _popdex_margin_mode(row) != "cross":
            continue

        if str(row.get("positionSide", "")).lower() not in {
            "none", "", direction,
        }:
            continue

        if (
            position
            and row.get("positionId") not in (None, "", "0")
            and str(row["positionId"]) != str(position["id"])
        ):
            continue

        if row.get("isReduceOnly") is not True:
            raise PopdexError(
                "POPDEX_PROTECTION_REDUCE_ONLY_UNVERIFIED"
            )

        if not isinstance(row.get("tpsl"), dict):
            raise PopdexError(
                "POPDEX_PROTECTION_SCHEMA_UNVERIFIED"
            )

        rows.append(row)

    return rows


def _native_protection_leg(row, is_tp):
    return _tpsl(row)[0 if is_tp else 1]


def _native_full_market_leg(row, is_tp):
    raw = row["tpsl"]

    prefix = "takeProfit" if is_tp else "stopLoss"

    return (
        raw.get("isFullPositionTpsl") is True
        and str(
            raw.get(prefix + "PriceType", "")
        ).lower() == "markprice"
        and str(
            raw.get(prefix + "ExecuteOrderType", "")
        ).lower() == "market"
    )



def _native_protection_plan(rows, is_tp, price):
    # PopDEX maintains one full-position TP/SL order.
    # Updating either leg replaces the entire previous order.

    full = [
        row for row in rows
        if row["tpsl"].get("isFullPositionTpsl") is True
    ]

    partial = [
        row for row in rows
        if row["tpsl"].get("isFullPositionTpsl") is not True
    ]

    # Never silently change partial-position protection.
    if partial:
        raise PopdexError(
            "POPDEX_COMBINED_PROTECTION_REQUIRES_MANUAL_REVIEW"
        )

    if len(full) > 1:
        raise PopdexError(
            "POPDEX_MULTIPLE_FULL_POSITION_PROTECTIONS"
        )

    other = Decimal(0)

    if full:

        existing = full[0]

        counterpart = _native_protection_leg(
            existing,
            not is_tp,
        )

        if counterpart is not None:

            if not _native_full_market_leg(
                existing,
                not is_tp,
            ):
                raise PopdexError(
                    "POPDEX_COMBINED_PROTECTION_REQUIRES_MANUAL_REVIEW"
                )

            other = counterpart

    tp, sl = (
        (price, other)
        if is_tp
        else (other, price)
    )

    # Include the previous full-position order even when
    # it contains only the opposite protection leg.
    return full, tp, sl



def _native_cancel_protection(client, row):
    target, data = _native_cancel_call(
        client.wallet,
        row["orderId"],
        conditional=True,
    )

    return _native_send(
        client,
        target,
        data,
        "TriggerOrderCancel",
        order_id=int(row["orderId"]),
    )


def _native_protection_confirmed(rows, oid, tp, sl):
    found = [
        row for row in rows
        if str(row["orderId"]) == str(oid)
    ]

    if len(found) != 1:
        return False

    row = found[0]
    actual_tp, actual_sl = _tpsl(row)

    return (
        (actual_tp or Decimal(0)) == tp
        and (actual_sl or Decimal(0)) == sl
        and row["tpsl"].get("isFullPositionTpsl") is True
        and (not tp or _native_full_market_leg(row, True))
        and (not sl or _native_full_market_leg(row, False))
    )


def _native_protection(client, account, op, request):
    market = _market(
        client,
        _requested_symbol(request),
    )

    direction = _native_position_direction(
        request.get("side")
    )

    is_tp = op == "set_tp"
    price = _d(request["price"])

    if price < 0 or price % _d(market["tickSize"]):
        raise PopdexError("POPDEX_INVALID_PROTECTION_PRICE")

    position = _native_target_position(
        client, market, direction
    )

    if position is None:
        raise PopdexError("POPDEX_POSITION_NOT_FOUND")

    expected = request.get("expected_position_size")

    if (
        expected is not None
        and _d(expected) != abs(_d(position["holdQty"]))
    ):
        raise PopdexError("POPDEX_POSITION_SIZE_CHANGED")

    rows = _native_protection_rows(
        client, market, direction, position
    )

    old, tp, sl = _native_protection_plan(
        rows, is_tp, price
    )

    mode = _native_position_mode(client, position)

    client.verify_agent()

    reports = []
    replacement = None
    ok = False

    if (
        len(old) == 1
        and _native_protection_confirmed(
            old, old[0]["orderId"], tp, sl
        )
    ):
        ok = True
        replacement = str(old[0]["orderId"])

    elif not old and not (tp or sl):
        ok = True

    else:

        if tp or sl:

            mark = _positive(
                client.ticker(market).get("markPrice")
            )

            if mark is None:
                raise PopdexError(
                    "POPDEX_MARK_PRICE_UNAVAILABLE"
                )

            if tp and (
                (direction == "long" and tp <= mark)
                or (direction == "short" and tp >= mark)
            ):
                raise PopdexError(
                    "POPDEX_INVALID_TP_DIRECTION"
                )

            if sl and (
                (direction == "long" and sl >= mark)
                or (direction == "short" and sl <= mark)
            ):
                raise PopdexError(
                    "POPDEX_INVALID_SL_DIRECTION"
                )

            if not old and len(client.active_orders()) >= MAX_OPEN_ORDERS:
                raise PopdexError(
                    "POPDEX_PROTECTION_REPLACEMENT_CAP_REACHED"
                )

            cid = uuid.uuid4().hex

            target, data = _native_tpsl_call(
                client.wallet,
                market["symbolId"],
                cid,
                "sell" if direction == "long" else "buy",
                direction if mode == "Hedge" else "none",
                tp,
                sl,
            )

            report = _native_send(
                client,
                target,
                data,
                "TriggerOrderCreate",
                market_id=int(market["symbolId"]),
                client_oid=cid,
            )

            reports.append(report)

            if report["status"] == "accepted":

                replacement = report["order_id"]

                for attempt in range(5):
                    fresh = _native_protection_rows(
                        client, market, direction, position
                    )

                    if _native_protection_confirmed(
                        fresh, replacement, tp, sl
                    ):
                        ok = True
                        break

                    if attempt < 4:
                        time.sleep(0.5)

        else:
            ok = True

        # Preserve old protection until replacement is verified.
        if ok:

            fresh = _native_protection_rows(
                client, market, direction, position
            )

            active = {
                str(row["orderId"]): row
                for row in fresh
            }

            for previous in old:

                oid = str(previous["orderId"])

                if oid == replacement or oid not in active:
                    continue

                if _tpsl(active[oid]) != _tpsl(previous):
                    ok = False
                    break

                report = _native_cancel_protection(
                    client, active[oid]
                )

                reports.append(report)

                if report["status"] != "accepted":
                    ok = False
                    break

            final = _native_protection_rows(
                client, market, direction, position
            )

            remaining = [
                row for row in final
                if _native_protection_leg(row, is_tp) is not None
            ]

            if price == 0:
                verified = not remaining

            else:
                verified = (
                    len(remaining) == 1
                    and str(remaining[0]["orderId"]) == replacement
                    and _native_protection_leg(
                        remaining[0], is_tp
                    ) == price
                )

            if replacement:
                verified = (
                    verified
                    and _native_protection_confirmed(
                        final, replacement, tp, sl
                    )
                )

            ok = ok and verified

    result = CanonicalPositionActionResult(
        operation=op,
        symbol=str(_requested_symbol(request)),
        verified=ok,
        status="success" if ok else "unknown",
        current_side=direction,
        price=_fmt(price),
        removed=ok and price == 0,
        exchange_order_id=replacement,
    )

    if ok:
        return make_success(
            op, name, account,
            position_action=result,
            data={"receipts": reports},
        )

    return make_failure(
        op, name, account,
        "POPDEX_PROTECTION_UNVERIFIED",
        "Review existing protection before retrying.",
        position_action=result,
        data={"receipts": reports},
    )


def capabilities():
    return ["balance", "positions_orders", "positions_management", "list_instruments",
            "resolve_instrument", "market_price"] + sorted(_NATIVE_WRITES)


def execute(request):
    operation = str(request.get("operation") or "").lower()
    account = str(request.get("account") or "").lower()
    try:
        if operation == "plan_ladder":
            return make_success(operation, name, account, data={"plan": _plan_ladder(request)})
        if operation not in capabilities():
            return make_failure(operation, name, account, "NOT_IMPLEMENTED", "PopDEX write operation is not yet implemented.")
        client = PopdexClient(account)
        if operation in _NATIVE_WRITES:
            return _native_execute(client, account, operation, request)
        if operation == "balance":
            return _balance(client, account)
        if operation == "positions_orders":
            orders = client.active_orders()
            futures = [row for row in orders if row.get("category") == "Futures"]
            return make_success(operation, name, account, positions=_positions(client, orders),
                                open_order_count=len(futures), order_groups=_groups(client, orders),
                                data={"account_open_orders_all_categories": len(orders), "account_open_order_cap": MAX_OPEN_ORDERS})
        if operation == "positions_management":
            return make_success(operation, name, account, positions=_positions(client))
        if operation == "list_instruments":
            query = request.get("query") or request.get("symbol") or request.get("requested_symbol")
            rows = [_market(client, query)] if query else client.markets()
            return make_success(operation, name, account, data={"instruments": [
                _instrument(market, query or market["symbol"]).to_dict()
                for market in rows if market.get("status") == "Trading"]})
        requested = _requested_symbol(request)
        market = _market(client, requested)
        if operation == "resolve_instrument":
            return make_success(operation, name, account, instrument=_instrument(market, requested))
        if operation == "market_price":
            return make_success(operation, name, account, market_price=_market_price(client, market, requested))
    except Exception as exc:
        message = str(exc)
        safe = message if re.fullmatch(r"(?:POPDEX_|HTTP_|INVALID_|MISSING_|CONFIRMED_)[A-Z0-9_]{1,120}", message) else type(exc).__name__
        return make_failure(operation, name, account, "POPDEX_REQUEST_ERROR", safe)
