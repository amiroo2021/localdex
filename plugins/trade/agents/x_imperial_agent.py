from __future__ import annotations

import re
from decimal import Decimal
from urllib.parse import quote

import requests
from dotenv import dotenv_values
from paths import env_file


BASE_URL = "https://api.imperial.trade/api/v1"

UNDERWRITER = 7

CREDENTIAL_PATTERN = re.compile(
    r"IMPERIAL_(.+)_(WALLET|SECRET|PROFILE_INDEX)"
)


class ImperialAPIError(RuntimeError):

    def __init__(
        self,
        code,
        status=None,
        message=None,
    ):
        self.code = str(code)
        self.status = status
        self.message = message

        text = self.code

        if status is not None:
            text += f" (HTTP {status})"

        if message:
            text += f": {message}"

        super().__init__(text)


def credential_map():

    found = {}

    for key, value in dotenv_values(
        env_file(),
        interpolate=False,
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
        if row.get("wallet") and row.get("secret")
    }


def list_accounts():
    return sorted(credential_map())


def _decimal(value):

    result = Decimal(str(value))

    if not result.is_finite():
        raise ValueError("IMPERIAL_INVALID_NUMBER")

    return result


def _fmt(value):
    return format(_decimal(value), "f")


def _increment(decimals):

    places = int(decimals)

    if not 0 <= places <= 18:
        raise ValueError(
            "IMPERIAL_INVALID_PRECISION"
        )

    return Decimal(1).scaleb(-places)


def _select_profile(rows, index):

    matching = [
        row for row in rows
        if row.get("profileIndex") == index
    ]

    if len(matching) != 1:
        raise ImperialAPIError(
            "IMPERIAL_PROFILE_UNAVAILABLE"
        )

    return matching[0]


class ImperialClient:

    def __init__(self, account):

        self.account = str(account).lower()

        credentials = credential_map().get(
            self.account
        )

        if not credentials:
            raise ImperialAPIError(
                "IMPERIAL_ACCOUNT_NOT_CONFIGURED"
            )

        self.wallet = credentials["wallet"]
        self.token = credentials["secret"]

        if self.token.lower().startswith(
            "bearer "
        ):
            self.token = self.token[7:].strip()

        if not re.fullmatch(
            r"[1-9A-HJ-NP-Za-km-z]{32,44}",
            self.wallet
        ):
            raise ImperialAPIError(
                "IMPERIAL_INVALID_WALLET"
            )

        if self.token.count(".") != 2:
            raise ImperialAPIError(
                "IMPERIAL_INVALID_JWT"
            )

        self.profile_index = int(
            credentials.get("profile_index") or 0
        )

        if not 0 <= self.profile_index <= 5:
            raise ImperialAPIError(
                "IMPERIAL_INVALID_PROFILE_INDEX"
            )

        self.session = requests.Session()
        self._balances = None
        self._markets = None
        self._profiles = None

    def close(self):
        self.session.close()

    def __enter__(self):

        try:
            self.balances(refresh=True)
            return self

        except Exception:
            self.close()
            raise

    def __exit__(self, *args):
        self.close()

    def _safe_message(self, value):

        if not isinstance(value, str):
            return None

        return (
            value
            .replace(self.token, "[REDACTED]")
            .replace(self.wallet, "[WALLET]")
            .replace("\n", " ")
        )[:300]

    def _get_once(
        self,
        endpoint,
        params=None,
        authenticated=True,
    ):

        if not endpoint.startswith("/"):
            raise ImperialAPIError(
                "IMPERIAL_INVALID_ENDPOINT"
            )

        headers = {
            "Accept": "application/json",
        }

        if authenticated:
            headers["Authorization"] = (
                f"Bearer {self.token}"
            )

        try:

            response = self.session.get(
                BASE_URL + endpoint,
                params=params,
                headers=headers,
                timeout=(8, 30),
                allow_redirects=False,
            )

        except requests.RequestException as exc:

            raise ImperialAPIError(
                "IMPERIAL_TRANSPORT_ERROR",
                message=type(exc).__name__,
            ) from None

        try:
            data = response.json()

        except ValueError:
            raise ImperialAPIError(
                "IMPERIAL_INVALID_RESPONSE",
                status=response.status_code,
            ) from None

        if response.status_code != 200:

            body = (
                data if isinstance(data, dict)
                else {}
            )

            code = (
                body.get("errorCode")
                or f"HTTP_{response.status_code}"
            )

            raise ImperialAPIError(
                self._safe_message(str(code)),
                status=response.status_code,
                message=self._safe_message(
                    body.get("error")
                ),
            )

        return data


    def get(self, *args, **kwargs):

        # Retry transient GET timeouts only.
        # This does not wrap any write endpoint.

        for attempt in range(3):

            try:

                return self._get_once(
                    *args, **kwargs
                )

            except ImperialAPIError as exc:

                message = str(exc)

                retryable = (
                    message.startswith(
                        "IMPERIAL_TRANSPORT_ERROR:"
                    )
                    and (
                        "ReadTimeout" in message
                        or "ConnectTimeout" in message
                        or "ConnectionError" in message
                    )
                )

                if not retryable or attempt == 2:
                    raise

                time.sleep(
                    0.5 * (2 ** attempt)
                )


    def balances(self, refresh=False):

        if self._balances is None or refresh:

            data = self.get("/mobile/balances")

            if (
                not isinstance(data, dict)
                or data.get("wallet") != self.wallet
            ):
                raise ImperialAPIError(
                    "IMPERIAL_WALLET_MISMATCH"
                )

            if not isinstance(
                data.get("profiles"), list
            ):
                raise ImperialAPIError(
                    "IMPERIAL_BALANCES_UNAVAILABLE"
                )

            self._balances = data["profiles"]

        return self._balances

    def profile_balance(self, refresh=False):

        row = _select_profile(
            self.balances(refresh),
            self.profile_index,
        )

        return (
            _decimal(row["usdc"])
            / Decimal(1_000_000)
        )

    def profiles(self, refresh=False):

        if self._profiles is None or refresh:

            wallet = quote(
                self.wallet, safe=""
            )

            data = self.get(
                f"/passthrough/users/{wallet}"
                "/profiles"
            )

            rows = data.get("profiles")

            if not isinstance(rows, list):
                raise ImperialAPIError(
                    "IMPERIAL_PROFILES_UNAVAILABLE"
                )

            self._profiles = rows

        return self._profiles

    def profile(self, refresh=False):

        return _select_profile(
            self.profiles(refresh),
            self.profile_index,
        )

    def markets(self, refresh=False):

        if self._markets is None or refresh:

            rows = self.get(
                "/armada/markets",
                authenticated=False,
            )

            if not isinstance(rows, list) or not rows:
                raise ImperialAPIError(
                    "IMPERIAL_MARKETS_UNAVAILABLE"
                )

            self._markets = rows

        return self._markets

    def market(self, requested):

        symbol = str(requested).strip().upper()

        markets = {
            row["symbol"].upper(): row
            for row in self.markets()
        }

        if symbol in markets:
            return markets[symbol]

        normalized = re.sub(
            r"[-_/]?(USDC|USDT|USD)(\.P)?$",
            "",
            symbol,
        )

        if normalized in markets:
            return markets[normalized]

        raise ImperialAPIError(
            "IMPERIAL_UNKNOWN_MARKET"
        )

    def book(self, symbol):

        market = self.market(symbol)

        data = self.get(
            "/armada/orderbook",
            params={
                "asset": market["symbol"],
                "depth": 1,
            },
            authenticated=False,
        )

        if not isinstance(data, dict):
            raise ImperialAPIError(
                "IMPERIAL_ORDERBOOK_UNAVAILABLE"
            )

        return data

    def margin(self, asset=None):

        params = {
            "wallet": self.wallet,
            "profileIndex": self.profile_index,
        }

        if asset:
            params["asset"] = asset

        data = self.get(
            "/armada/margin",
            params=params,
        )

        if not isinstance(data, dict):
            raise ImperialAPIError(
                "IMPERIAL_MARGIN_UNAVAILABLE"
            )

        return data

    def _account_read(self, data):

        if not isinstance(data, dict):
            raise ImperialAPIError(
                "IMPERIAL_INVALID_ACCOUNT_READ"
            )

        evidence = data.get("accountRead")

        if not isinstance(evidence, dict):
            raise ImperialAPIError(
                "IMPERIAL_ACCOUNT_EVIDENCE_MISSING"
            )

        if (
            evidence.get("version") != 1
            or evidence.get("walletAddress")
            != self.wallet
        ):
            raise ImperialAPIError(
                "IMPERIAL_ACCOUNT_EVIDENCE_MISMATCH"
            )

        status = str(
            evidence.get("status") or ""
        ).lower()

        coverage = str(
            evidence.get("coverage") or ""
        ).lower()

        if (
            evidence.get("missingSources")
            or "partial" in status
            or "partial" in coverage
        ):
            raise ImperialAPIError(
                "IMPERIAL_PARTIAL_ACCOUNT_READ"
            )

        return evidence

    def positions_response(self):

        data = self.get(
            "/positions",
            params={
                "walletAddress": self.wallet,
                "accountReadVersion": 1,
            },
        )

        self._account_read(data)

        if not isinstance(
            data.get("dataList"), list
        ):
            raise ImperialAPIError(
                "IMPERIAL_POSITIONS_UNAVAILABLE"
            )

        return data

    def position_rows(self):

        rows = self.positions_response()["dataList"]

        return [
            row for row in rows
            if row.get("profileIndex")
            == self.profile_index
        ]

    def orders_response(self):

        data = self.get(
            "/orders",
            params={
                "walletAddress": self.wallet,
                "accountReadVersion": 1,
                "includeTrailingStops": "true",
            },
        )

        self._account_read(data)

        if not isinstance(
            data.get("passthroughOrders"), list
        ):
            raise ImperialAPIError(
                "IMPERIAL_ORDERS_UNAVAILABLE"
            )

        return data

    def active_orders(self):

        wallet = quote(
            self.wallet, safe=""
        )

        result = []
        seen = set()
        offset = 0

        while True:

            if offset > 5000:
                raise ImperialAPIError(
                    "IMPERIAL_ORDER_PAGINATION_LIMIT"
                )

            data = self.get(
                f"/passthrough/users/{wallet}/orders",
                params={
                    "status": "active",
                    "profile_index": self.profile_index,
                    "limit": 500,
                    "offset": offset,
                },
            )

            if data.get("statusFilter") != "active":
                raise ImperialAPIError(
                    "IMPERIAL_ACTIVE_FILTER_NOT_APPLIED"
                )

            rows = data.get("orders")

            if not isinstance(rows, list):
                raise ImperialAPIError(
                    "IMPERIAL_INVALID_ORDER_PAGE"
                )

            count = data.get("count")

            if (
                not isinstance(count, int)
                or count != len(rows)
                or not isinstance(
                    data.get("hasMore"), bool
                )
            ):
                raise ImperialAPIError(
                    "IMPERIAL_INVALID_ORDER_PAGE"
                )

            for row in rows:

                if row.get("profileIndex") != (
                    self.profile_index
                ):
                    raise ImperialAPIError(
                        "IMPERIAL_ORDER_PROFILE_MISMATCH"
                    )

                order_id = row.get("orderPda")

                if not order_id or order_id in seen:
                    raise ImperialAPIError(
                        "IMPERIAL_ORDER_PAGINATION_CHANGED"
                    )

                seen.add(order_id)
                result.append(row)

            if not data["hasMore"]:
                return result

            if count <= 0:
                raise ImperialAPIError(
                    "IMPERIAL_INVALID_PAGINATION"
                )

            offset += count

    def native_constraints(self, symbol):

        market = self.market(symbol)
        profile = self.profile()

        mode = profile.get("marginMode")

        if mode not in {"unified", "isolated"}:
            raise ImperialAPIError(
                "IMPERIAL_UNKNOWN_MARGIN_MODE"
            )

        leverage_field = (
            "crossMaxLeverage"
            if mode == "unified"
            else "maxLeverage"
        )

        return {
            "symbol": market["symbol"],
            "market_id": market["marketId"],
            "size_increment": _fmt(
                _increment(market["sizeDecimals"])
            ),
            "price_increment": _fmt(
                _increment(market["priceDecimals"])
            ),
            "minimum_size": _fmt(
                market["minBaseAmount"]
            ),
            "minimum_notional": _fmt(
                market["minQuoteAmount"]
            ),
            "maximum_leverage": _fmt(
                market[leverage_field]
            ),
            "margin_mode": mode,
            "reduce_only": market["reduceOnly"],
            "margin_tiers": market.get(
                "marginTiers"
            ),
        }


# PHASE 2C — Canonical LocalDex integration

import uuid
from collections import defaultdict
from decimal import ROUND_HALF_UP

from plugins.trade.canonical import (
    CanonicalInstrument,
    CanonicalMarketPrice,
    CanonicalPosition,
    CanonicalPortfolioSummary,
    CanonicalOrderGroup,
    normalize_balance,
    make_success,
    make_failure,
)
from plugins.trade.canonical import native_funding_text

from plugins.trade.ladder_math import (
    prepare_futures_ladder_plan,
    seal_confirmed_futures_plan,
    confirmed_futures_children,
)


name = "imperial"


def _optional_number(value):

    if value is None or value == "":
        return None

    return _decimal(value)


def _optional_text(value):

    number = _optional_number(value)

    return (
        _fmt(number)
        if number is not None
        else None
    )


def _requested_symbol(request):

    symbol = (
        request.get("symbol")
        or request.get("requested_symbol")
        or request.get("native_symbol")
        or request.get("instrument")
    )

    if isinstance(symbol, dict):
        symbol = (
            symbol.get("native_symbol")
            or symbol.get("symbol")
        )

    if not symbol:
        raise ValueError("MISSING_SYMBOL")

    return str(symbol)


def _instrument(market, requested):

    symbol = market["symbol"]

    return CanonicalInstrument(
        requested_symbol=str(requested),
        symbol=symbol,
        display_name=f"{symbol}-USD",
        native_symbol=symbol,
        display_symbol=symbol,
        base=symbol,
        quote="USDC",
        market_type="perp",
        price_increment=_fmt(
            _increment(market["priceDecimals"])
        ),
        size_increment=_fmt(
            _increment(market["sizeDecimals"])
        ),
        minimum_size=_fmt(
            market["minBaseAmount"]
        ),
        minimum_notional=_fmt(
            market["minQuoteAmount"]
        ),
    )


def _market_price(client, market, requested):

    book = client.book(market["symbol"])

    stats = book.get("stats") or {}

    mark = stats.get("markPrice")

    if mark is None or _decimal(mark) <= 0:
        raise ImperialAPIError(
            "IMPERIAL_MARK_PRICE_UNAVAILABLE"
        )

    fields = _instrument(
        market, requested
    ).to_dict()

    fields.update({
        "market": market["symbol"],
        "mark_price": _fmt(mark),
        "price": _fmt(mark),
        "oracle_price": _optional_text(
            stats.get("indexPrice")
        ),
        "last_external_price": _optional_text(
            stats.get("lastTradePrice")
        ),
        "volume_24h_quote": _optional_text(
            market.get("volume24hUsd")
        ),
        "volume_24h_usd": _optional_text(
            market.get("volume24hUsd")
        ),
        "change_24h_pct": _optional_text(
            stats.get("dailyPriceChangePct")
        ),
    })

    return CanonicalMarketPrice(**fields)


def _verified_positions(client):

    data = client.positions_response()

    evidence = data["accountRead"]

    if (
        evidence.get("status") != "available"
        or evidence.get("coverage")
        != "required_account_reads"
        or evidence.get("visibility") != "owner"
        or evidence.get("missingSources")
        or data.get("unavailablePositionDetails")
    ):

        raise ImperialAPIError(
            "IMPERIAL_POSITIONS_NOT_VERIFIED"
        )

    rows = data["dataList"]

    if any(
        row.get("profileIndex") is None
        for row in rows
    ):
        raise ImperialAPIError(
            "IMPERIAL_POSITION_PROFILE_UNKNOWN"
        )

    return [
        row for row in rows
        if row.get("profileIndex")
        == client.profile_index
        and str(row.get("status", "")).lower()
        == "open"
    ]


def _position_quantity(client, row):

    native_quantity = _optional_number(
        row.get("sizeTokenAmount")
    )

    if native_quantity is not None:
        return abs(native_quantity)

    entry = _optional_number(
        row.get("entryPrice")
    )

    notional = _optional_number(
        row.get("sizeUsd")
    )

    if (
        entry is None
        or entry <= 0
        or notional is None
    ):
        raise ImperialAPIError(
            "IMPERIAL_POSITION_SIZE_UNAVAILABLE"
        )

    market = client.market(row["asset"])

    step = _increment(
        market["sizeDecimals"]
    )

    # USD entry notional converted to base units.
    # Actual filled base quantity will be qualified
    # against a nonempty live position.

    return (
        abs(notional) / entry
    ).quantize(
        step,
        rounding=ROUND_HALF_UP,
    )


def _protection_role(direction, condition):

    condition = str(condition).lower()

    if condition in {"0", "above"}:
        return (
            "tp" if direction == "long" else "sl"
        )

    if condition in {"1", "below"}:
        return (
            "sl" if direction == "long" else "tp"
        )

    return None


def _position_protections(row):

    direction = str(row["side"]).lower()

    tp = []
    sl = []

    for order in row.get("tpslOrders") or []:

        kind = re.sub(
            r"[^a-z0-9]",
            "",
            str(order.get("orderType", "")).lower()
        )

        price = _optional_number(
            order.get("triggerPriceUsd")
        )

        if price is None or price <= 0:
            continue

        if kind in {"tp", "takeprofit"}:
            role = "tp"

        elif kind in {"sl", "stoploss"}:
            role = "sl"

        elif kind in {"2", "stoplimit", "stop"}:
            role = _protection_role(
                direction,
                order.get("triggerCondition"),
            )

        else:
            continue

        if role == "tp":
            tp.append(_fmt(price))

        elif role == "sl":
            sl.append(_fmt(price))

    return tp, sl


def _positions(client, rows):

    result = []

    for row in rows:

        direction = str(row["side"]).lower()

        if direction not in {"long", "short"}:
            raise ImperialAPIError(
                "IMPERIAL_UNKNOWN_POSITION_SIDE"
            )

        quantity = _position_quantity(
            client, row
        )

        pnl = _optional_text(
            row.get("pnlUsd")
        )

        tp, sl = _position_protections(row)

        funding_amount = native_funding_text(
            row.get("accruedFundingUsd")
        )

        result.append(
            CanonicalPosition(
                symbol=row["asset"],
                exchange_instrument=row["asset"],
                side=direction,
                size=_fmt(quantity),
                entry_price=_optional_text(
                    row.get("entryPrice")
                ),
                mark=_optional_text(
                    row.get("markPrice")
                ),
                pnl=pnl,
                pnl_usd=pnl,
                tp=tp[0] if len(tp) == 1 else None,
                sl=sl[0] if len(sl) == 1 else None,
                tp_count=len(tp),
                sl_count=len(sl),
                funding_amount=funding_amount,
                funding_currency="USD" if funding_amount is not None else None,
                funding_sign_convention="expense" if funding_amount is not None else None,
            )
        )

    return result


def _balance(client, account):

    cash = client.profile_balance()

    profile = client.profile()

    rows = _verified_positions(client)

    positions = _positions(client, rows)

    notionals = []

    for position in positions:

        mark = _optional_number(position.mark)

        if mark is None:
            notionals = None
            break

        notionals.append(
            _decimal(position.size) * mark
        )

    total_position_value = (
        _fmt(sum(notionals, Decimal(0)))
        if notionals is not None
        else None
    )

    # Isolated account totals need separate seat reads.
    # Do not silently label partial balances as equity.

    if (
        profile.get("marginMode") != "unified"
        or any(
            row.get("sunriseMarginSeat")
            for row in rows
        )
    ):

        return make_success(
            "balance", name, account,
            balance=normalize_balance(cash, "USDC"),
            data={
                "profile_index": client.profile_index,
                "balance_scope": "profile_cash_only",
                "portfolio_complete": False,
            },
        )

    margin = client.margin()

    collateral = _optional_number(
        margin.get("collateralUsd")
    )

    equity = _optional_number(
        margin.get("effectiveCollateralUsd")
    )

    withdrawable = _optional_number(
        margin.get("withdrawableNowUsd")
    )

    initial_margin = _optional_number(
        margin.get("initialMarginUsd")
    )

    if collateral is None or equity is None:
        raise ImperialAPIError(
            "IMPERIAL_CROSS_BALANCE_UNAVAILABLE"
        )

    wallet_balance = cash + collateral

    return make_success(
        "balance", name, account,

        balance=normalize_balance(
            wallet_balance,
            "USDC",
        ),

        portfolio_summary=CanonicalPortfolioSummary(
            account_value=_fmt(cash + equity),
            withdrawable=(
                _fmt(cash + withdrawable)
                if withdrawable is not None
                else None
            ),
            margin_used=(
                _fmt(initial_margin)
                if initial_margin is not None
                else None
            ),
            total_position_value=total_position_value,
            unit="USDC",
        ),

        data={
            "profile_index": client.profile_index,
            "margin_mode": profile["marginMode"],
            "profile_cash_usdc": _fmt(cash),
            "cross_collateral_usdc": _fmt(collateral),
            "cross_equity_usdc": _fmt(equity),
            "free_collateral_usdc": _optional_text(
                margin.get("freeCollateralUsd")
            ),
            "available_balance": (
                _fmt(
                    cash + _decimal(
                        margin["freeForOpensUsd"]
                    )
                )
                if margin.get("freeForOpensUsd")
                is not None
                else None
            ),
        },
    )


def _verified_orders(client):

    data = client.orders_response()
    evidence = data["accountRead"]

    if (
        evidence.get("status") != "available"
        or evidence.get("coverage")
        != "required_account_reads"
        or evidence.get("visibility") != "owner"
        or evidence.get("missingSources")
    ):
        raise ImperialAPIError(
            "IMPERIAL_ORDERS_NOT_VERIFIED"
        )

    detailed = {
        row["orderPda"]: row
        for row in data["passthroughOrders"]
        if row.get("orderPda")
    }

    return [
        {
            **detailed.get(row["orderPda"], {}),
            **row,
        }
        for row in client.active_orders()
    ]



# Verified Imperial native token identifications.
_IMPERIAL_TOKEN_MINTS = {
    "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh": "BTC",
    "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs": "ETH",
    "So11111111111111111111111111111111111111112": "SOL",
    "98sMhvDwXj1RQi5c5Mndm3vPe9cBqPrbLaufMXFNMh5g": "HYPE",
}

_IMPERIAL_BASE58 = (
    "123456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    "abcdefghijkmnopqrstuvwxyz"
)


def _imperial_symbol_from_mint(mint):

    if not isinstance(mint, str):
        return None

    known = _IMPERIAL_TOKEN_MINTS.get(mint)

    if known is not None:
        return known

    if not 32 <= len(mint) <= 44:
        return None

    number = 0

    try:

        for character in mint:

            number = (
                number * 58
                + _IMPERIAL_BASE58.index(character)
            )

    except ValueError:
        return None

    raw = number.to_bytes(
        (number.bit_length() + 7) // 8,
        "big"
    )

    leading_zeroes = (
        len(mint) - len(mint.lstrip("1"))
    )

    raw = b"\x00" * leading_zeroes + raw

    if len(raw) != 32:
        return None

    prefix = b"imperial-sunrise"

    if not raw.startswith(prefix):
        return None

    symbol_bytes = raw[len(prefix):].rstrip(b"\x00")

    if not symbol_bytes:
        return None

    if any(
        not 33 <= value <= 126
        for value in symbol_bytes
    ):
        return None

    return symbol_bytes.decode("ascii")


def _order_symbol(client, row, positions):

    lifecycle = row.get("lifecycleId")

    if lifecycle:

        for position in positions:

            if position.get("id") == lifecycle:
                return (
                    position["asset"],
                    position["asset"],
                )

    detail = row.get("orderData")

    if not isinstance(detail, dict):
        detail = {}

    for candidate in (
        row.get("symbol"),
        row.get("asset"),
        detail.get("symbol"),
        detail.get("assetSymbol"),
        _imperial_symbol_from_mint(
            row.get("marketMint")
        ),
        row.get("marketMint"),
    ):

        if not candidate:
            continue

        try:
            symbol = client.market(
                candidate
            )["symbol"]

            return symbol, symbol

        except ImperialAPIError:
            pass

    # Preserve the real native identifier rather
    # than inventing a market symbol.

    mint = str(
        row.get("marketMint") or "UNKNOWN"
    )

    return (
        f"MINT:{mint[:6]}...{mint[-4:]}",
        mint,
    )


def _order_classification(row):

    direction = str(row.get("side", "")).lower()
    action = str(row.get("action", "")).lower()

    if direction in {"0", "long", "buy"}:
        direction = "long"

    elif direction in {"1", "short", "sell"}:
        direction = "short"

    else:
        return "unknown", "unknown", False, "ORDER"

    reducing = action in {
        "1", "decrease", "close", "reduce"
    }

    side = (
        "buy" if direction == "long" else "sell"
    )

    if reducing:
        side = "sell" if side == "buy" else "buy"

    kind = re.sub(
        r"[^a-z0-9]", "",
        str(row.get("orderType", "")).lower()
    )

    if kind in {"1", "limit"}:

        return (
            side,
            "close_limit" if reducing
            else "entry_limit",
            reducing,
            "LIMIT",
        )

    if reducing and kind in {
        "2", "stoplimit", "stop",
        "tp", "sl", "takeprofit", "stoploss"
    }:

        role = _protection_role(
            direction,
            row.get("triggerCondition"),
        )

        if kind in {"tp", "takeprofit"}:
            role = "tp"

        elif kind in {"sl", "stoploss"}:
            role = "sl"

        if role == "tp":
            return side, "take_profit", True, "TP"

        if role == "sl":
            return side, "stop_loss", True, "SL"

    return (
        side,
        "other",
        reducing,
        str(row.get("orderType") or "ORDER").upper(),
    )


def _imperial_group_decimal(raw):

    if raw is None:
        return None

    try:
        value = Decimal(str(raw))

    except (ArithmeticError, ValueError, TypeError):
        return None

    return value if value.is_finite() else None


def _imperial_order_price(row):

    detail = row.get("orderData")

    if not isinstance(detail, dict):
        detail = {}

    for raw in (
        row.get("triggerPriceUsd"),
        detail.get("triggerPriceUsd"),
    ):

        value = _imperial_group_decimal(raw)

        if value is not None and value > 0:
            return value

    venue = str(
        row.get("underwriter") or ""
    ).lower()

    if venue not in {"sunrise", "armada", "7"}:
        return None

    raw = _imperial_group_decimal(
        row.get("triggerPrice")
    )

    if raw is None or raw <= 0:
        return None

    return raw / Decimal(1_000_000_000)


def _imperial_entry_state(row):

    state = row.get("venueOrderState")

    if not isinstance(state, dict):
        return None

    data = state.get("data")

    if not isinstance(data, dict):
        return None

    if data.get("kind") != "resting_limit":
        return None

    target = _imperial_group_decimal(
        data.get("target_size_usd")
    )

    filled = _imperial_group_decimal(
        data.get("filled_size_usd")
    )

    if target is None or filled is None:
        return None

    if target <= 0 or filled < 0 or filled > target:
        return None

    return target, filled


def _order_price_size(
    row,
    orders_by_id=None,
    positions=None,
):

    price = _imperial_order_price(row)

    _, classification, reducing, _ = (
        _order_classification(row)
    )

    if classification == "entry_limit":

        state = _imperial_entry_state(row)

        if price is None or state is None:
            return price, None

        target, filled = state

        remaining_usd = (
            target - filled
        ) / Decimal(1_000_000)

        return price, remaining_usd / price

    if not reducing:
        return price, None

    if row.get("boundNowhere") is True:
        return price, None

    detail = row.get("orderData")

    if not isinstance(detail, dict):
        detail = {}

    close_bps = _imperial_group_decimal(
        detail.get("close_bps")
    )

    if close_bps is None:

        size_usd = _imperial_group_decimal(
            row.get("sizeUsd")
        )

        if size_usd == 0:
            close_bps = Decimal(10_000)

    if (
        close_bps is None
        or close_bps <= 0
        or close_bps > 10_000
        or close_bps != close_bps.to_integral_value()
    ):
        return price, None

    fraction = close_bps / Decimal(10_000)

    lifecycle = row.get("lifecycleId")

    if lifecycle:

        matches = [
            position
            for position in (positions or [])
            if position.get("id") == lifecycle
            and position.get("profileIndex")
                == row.get("profileIndex")
            and position.get("underwriter")
                == row.get("underwriter")
            and str(position.get("side")).lower()
                == str(row.get("side")).lower()
        ]

        if len(matches) == 1:

            base_size = _imperial_group_decimal(
                matches[0].get("sizeTokenAmount")
            )

            if base_size is not None and base_size > 0:
                return price, base_size * fraction

        # Do not infer the base quantity from ambiguous
        # USD fields on an open position.
        return price, None

    # TP/SL attached to an unfilled entry.
    parent_id = row.get("parentOrderPda")

    parent = (orders_by_id or {}).get(parent_id)

    if not isinstance(parent, dict):
        return price, None

    for field in (
        "marketMint",
        "profileIndex",
        "underwriter",
        "side",
    ):

        if parent.get(field) != row.get(field):
            return price, None

    _, parent_class, parent_reducing, _ = (
        _order_classification(parent)
    )

    if parent_class != "entry_limit" or parent_reducing:
        return price, None

    parent_price = _imperial_order_price(parent)
    parent_state = _imperial_entry_state(parent)

    if parent_price is None or parent_state is None:
        return price, None

    target, filled = parent_state

    if filled != 0:
        # A partially filled parent can transition its
        # protections to a live position.
        return price, None

    parent_base = (
        target / Decimal(1_000_000)
    ) / parent_price

    return price, parent_base * fraction


def _groups(client, orders, positions):

    grouped = defaultdict(list)

    orders_by_id = {
        row["orderPda"]: row
        for row in orders
        if row.get("orderPda")
    }

    for row in orders:

        symbol, native = _order_symbol(
            client, row, positions
        )

        side, classification, reducing, kind = (
            _order_classification(row)
        )

        grouped[(
            symbol,
            native,
            side,
            classification,
            reducing,
            kind,
        )].append(row)

    result = []

    for key, items in grouped.items():

        (
            symbol, native, side,
            classification, reducing, kind
        ) = key

        values = [
            _order_price_size(
                row, orders_by_id, positions
            )
            for row in items
        ]

        prices = [p for p, q in values]
        sizes = [q for p, q in values]

        total = None
        vwap = None

        if all(q is not None for q in sizes):

            total = sum(sizes, Decimal(0))

            if (
                total > 0
                and classification in {
                    "entry_limit", "close_limit"
                }
                and all(
                    p is not None for p in prices
                )
            ):
                vwap = (
                    sum(
                        (p * q for p, q in values),
                        Decimal(0),
                    ) / total
                )

        known_prices = [
            p for p in prices
            if p is not None
        ]

        complete_prices = (
            len(known_prices) == len(items)
        )

        result.append(
            CanonicalOrderGroup(
                symbol=symbol,
                exchange_instrument=native,
                side=side,
                classification=classification,
                display_type=kind,
                reduce_only=reducing,
                order_count=len(items),
                total_size=_optional_text(total),
                vwap=_optional_text(vwap),
                min_price=(
                    _fmt(min(known_prices))
                    if complete_prices else None
                ),
                max_price=(
                    _fmt(max(known_prices))
                    if complete_prices else None
                ),
                trigger_price=(
                    _fmt(known_prices[0])
                    if complete_prices
                    and classification not in {
                        "entry_limit", "close_limit"
                    }
                    and min(known_prices)
                        == max(known_prices)
                    else None
                ),
                limit_price=(
                    _fmt(known_prices[0])
                    if complete_prices
                    and classification in {
                        "entry_limit", "close_limit"
                    }
                    and min(known_prices)
                        == max(known_prices)
                    else None
                ),
                order_ids=[
                    row["orderPda"]
                    for row in items
                ],
            )
        )

    return result


def ladder_constraints(request):

    account = str(request["account"]).lower()

    side = str(request.get("side", "")).lower()

    if side not in {"buy", "sell"}:
        raise ValueError("INVALID_SIDE")

    with ImperialClient(account) as client:

        requested = _requested_symbol(request)

        native = client.native_constraints(
            requested
        )

        symbol = native["symbol"]

        if native["reduce_only"]:
            raise ImperialAPIError(
                "IMPERIAL_MARKET_REDUCE_ONLY"
            )

        book = client.book(symbol)

        stats = book.get("stats") or {}

        mark = _optional_number(
            stats.get("markPrice")
        )

        if mark is None or mark <= 0:
            raise ImperialAPIError(
                "IMPERIAL_MARK_PRICE_UNAVAILABLE"
            )

        from decimal import (
            ROUND_FLOOR,
            localcontext,
        )

        # Native signed int64 USD wire ceiling.
        wire_notional_max = (
            Decimal(2**63 - 1)
            / Decimal(1_000_000)
        )

        maximum_notional = wire_notional_max

        maximum_notional_source = "wire_int64"

        tiers = native.get("margin_tiers")

        if tiers:

            tier_max = max(
                _decimal(row["upToUsd"])
                for row in tiers
            )

            if tier_max <= 0:
                raise ImperialAPIError(
                    "IMPERIAL_INVALID_MARGIN_TIER"
                )

            maximum_notional = min(
                tier_max,
                wire_notional_max,
            )

            maximum_notional_source = "margin_tiers"

        requested_prices = [
            _decimal(request[key])
            for key in ("start_price", "end_price")
            if request.get(key) is not None
        ]

        reference_price = (
            max(requested_prices)
            if requested_prices else mark
        )

        if reference_price <= 0:
            raise ValueError(
                "IMPERIAL_INVALID_REFERENCE_PRICE"
            )

        step = _decimal(
            native["size_increment"]
        )

        tick = _decimal(
            native["price_increment"]
        )

        with localcontext() as context:

            context.prec = 60

            maximum_size = (
                maximum_notional
                / reference_price
                / step
            ).to_integral_value(
                rounding=ROUND_FLOOR
            ) * step

            maximum_limit_price = (
                Decimal(2**63 - 1)
                / Decimal(1_000_000_000)
                / tick
            ).to_integral_value(
                rounding=ROUND_FLOOR
            ) * tick

        if maximum_size <= 0:
            raise ImperialAPIError(
                "IMPERIAL_MAXIMUM_SIZE_UNAVAILABLE"
            )

        return {
            "symbol": symbol,
            "account": account,
            "market_id": native["market_id"],

            "maximum_size": _fmt(maximum_size),

            "maximum_notional": _fmt(
                maximum_notional
            ),

            "maximum_notional_source": (
                maximum_notional_source
            ),

            "maximum_size_reference_price": _fmt(
                reference_price
            ),

            "maximum_limit_price": _fmt(
                maximum_limit_price
            ),
            "profile_index": client.profile_index,
            "margin_mode": native["margin_mode"],

            "price_increment": native[
                "price_increment"
            ],

            "size_increment": native[
                "size_increment"
            ],

            "minimum_size": native[
                "minimum_size"
            ],

            "minimum_notional": native[
                "minimum_notional"
            ],

            "minimum_limit_price": native[
                "price_increment"
            ],

            "maximum_leverage": native[
                "maximum_leverage"
            ],

            "minimum_orders": 1,

            # Shared LocalDex maximum, not
            # Imperial's rolling-hour allowance.
            "maximum_orders": 512,

            # Independent entries are submitted
            # individually.
            "maximum_batch_orders": 1,

            "mark_price": _fmt(mark),
            "index_price": _optional_text(
                stats.get("indexPrice")
            ),
            "best_bid": _optional_text(
                book.get("bestBid")
            ),
            "best_ask": _optional_text(
                book.get("bestAsk")
            ),

            "price_rounding": "nearest",
            "single_order": "midpoint",
            "allow_duplicate_prices": True,
        }


def _validate_children(prices, sizes, snapshot):

    tick = _decimal(
        snapshot["price_increment"]
    )

    step = _decimal(
        snapshot["size_increment"]
    )

    minimum = _decimal(
        snapshot["minimum_size"]
    )

    min_notional = _decimal(
        snapshot["minimum_notional"]
    )

    if len(prices) != len(sizes) or not prices:
        raise ValueError(
            "IMPERIAL_INVALID_LADDER_CHILDREN"
        )

    for raw_price, raw_size in zip(prices, sizes):

        price = _decimal(raw_price)
        size = _decimal(raw_size)

        if (
            price <= 0
            or size < minimum
            or price % tick != 0
            or size % step != 0
            or price * size < min_notional
        ):
            raise ValueError(
                "IMPERIAL_INVALID_LADDER_CHILD"
            )


def finalize_ladder_plan(plan, request):

    routed = dict(request, exchange=name)

    tif = str(
        request.get("time_in_force") or "GTC"
    ).upper()

    if tif != "GTC":
        raise ValueError(
            "IMPERIAL_UNSUPPORTED_TIME_IN_FORCE"
        )

    finalized = dict(plan)

    finalized["_imperial_plan_id"] = (
        uuid.uuid4().hex
    )

    finalized["_imperial_time_in_force"] = tif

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

    # Execution operations will be enabled
    # after their implementation and testing.

    return [
        "balance",
        "positions_orders",
        "positions_management",
        "list_instruments",
        "resolve_instrument",
        "market_price",
    ]


def execute(request):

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
                data={
                    "plan": _plan_ladder(request)
                },
            )

        with ImperialClient(account) as client:

            if operation == "balance":
                return _balance(client, account)

            if operation in {
                "positions_orders",
                "positions_management",
            }:

                rows = _verified_positions(client)

                positions = _positions(
                    client, rows
                )

                if operation == "positions_management":

                    return make_success(
                        operation, name, account,
                        positions=positions,
                    )

                orders = _verified_orders(client)

                return make_success(
                    operation, name, account,
                    positions=positions,
                    open_order_count=len(orders),
                    order_groups=_groups(
                        client, orders, rows
                    ),
                )

            if operation == "list_instruments":

                query = (
                    request.get("query")
                    or request.get("symbol")
                    or request.get("requested_symbol")
                )

                if query:

                    instruments = [
                        _instrument(
                            client.market(query),
                            query,
                        ).to_dict()
                    ]

                else:

                    instruments = [
                        _instrument(
                            market,
                            market["symbol"],
                        ).to_dict()

                        for market in sorted(
                            client.markets(),
                            key=lambda row: row["symbol"]
                        )
                    ]

                return make_success(
                    operation, name, account,
                    data={"instruments": instruments},
                )

            if operation in {
                "resolve_instrument",
                "market_price",
            }:

                requested = _requested_symbol(
                    request
                )

                market = client.market(requested)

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
            "Imperial operation not yet enabled.",
        )

    except ImperialAPIError as exc:

        return make_failure(
            operation, name, account,
            "IMPERIAL_API_ERROR",
            str(exc),
            exchange_reason=exc.code,
        )

    except Exception as exc:

        message = str(exc)

        return make_failure(
            operation, name, account,
            "IMPERIAL_REQUEST_ERROR",
            (
                message
                if message.startswith(
                    (
                        "IMPERIAL_",
                        "INVALID_",
                        "MISSING_",
                        "CONFIRMED_",
                    )
                ) and len(message) < 200
                else type(exc).__name__
            ),
        )


# PHASE 3A — Native execution transport

from decimal import ROUND_CEILING
from decimal import ROUND_FLOOR
from decimal import localcontext


MAX_WIRE_INT = 2**63 - 1
USD_SCALE = Decimal(1_000_000)
PRICE_SCALE = Decimal(1_000_000_000)

DEFAULT_SLIPPAGE_BPS = 50


class ImperialUncertainError(ImperialAPIError):
    pass


def _wire_integer(value, scale, rounding):

    with localcontext() as context:

        context.prec = 60

        result = int(
            (_decimal(value) * scale)
            .to_integral_value(rounding=rounding)
        )

    if not 0 <= result <= MAX_WIRE_INT:
        raise ValueError(
            "IMPERIAL_WIRE_INTEGER_OUT_OF_RANGE"
        )

    return result


def _wire_usd(value):

    return _wire_integer(
        value,
        USD_SCALE,
        ROUND_CEILING,
    )


def _wire_trigger_price(value):

    return _wire_integer(
        value,
        PRICE_SCALE,
        ROUND_HALF_UP,
    )


def _wire_market_price(value):

    return _wire_integer(
        value,
        USD_SCALE,
        ROUND_HALF_UP,
    )


def _post_json(client, endpoint, payload):

    allowed = {
        "/mobile/orders",
        "/mobile/orders/preflight",
        "/mobile/orders/cancel",
        "/mobile/orders/cancel-market",
        "/mobile/orders/update",
        "/mobile/orders/batch",
    }

    if endpoint not in allowed:
        raise ValueError(
            "IMPERIAL_UNSUPPORTED_WRITE_ENDPOINT"
        )

    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {client.token}",
    }

    try:

        response = client.session.post(
            BASE_URL + endpoint,
            json=payload,
            headers=headers,
            timeout=(8, 90),
            allow_redirects=False,
        )

    except requests.RequestException as exc:

        # Never automatically retransmit a write
        # whose transport outcome is uncertain.

        raise ImperialUncertainError(
            "IMPERIAL_SUBMISSION_UNKNOWN",
            message=type(exc).__name__,
        ) from None

    status = response.status_code

    try:
        body = response.json()

    except ValueError:
        body = {}

    if not isinstance(body, dict):
        body = {}

    code = client._safe_message(
        str(
            body.get("errorCode")
            or f"HTTP_{status}"
        )
    )

    message = client._safe_message(
        body.get("error")
    )

    if 200 <= status < 300:

        if not body:
            raise ImperialUncertainError(
                "IMPERIAL_INVALID_WRITE_RECEIPT",
                status=status,
            )

        return body

    # These are definitive HTTP-level refusals
    # documented by Imperial.

    if status in {400, 401, 413, 429}:

        raise ImperialAPIError(
            code,
            status=status,
            message=message,
        )

    # Do not assume that a 5xx or another
    # unexpected response means nothing landed.

    raise ImperialUncertainError(
        code,
        status=status,
        message=message,
    )


def _cross_leverage_context(
    client,
    symbol,
    requested_leverage=None,
):

    data = client.get(
        "/armada/leverage",
        params={
            "wallet": client.wallet,
            "profileIndex": client.profile_index,
            "market": symbol,
        },
    )

    if data.get("profileIndex") != (
        client.profile_index
    ):
        raise ImperialAPIError(
            "IMPERIAL_LEVERAGE_PROFILE_MISMATCH"
        )

    rows = [
        row for row in data.get("markets", [])
        if row.get("market") == symbol
    ]

    if len(rows) != 1:
        raise ImperialAPIError(
            "IMPERIAL_LEVERAGE_UNAVAILABLE"
        )

    row = rows[0]

    current = _decimal(row["leverage"])

    maximum = _decimal(row["maxLeverage"])

    if requested_leverage is None:

        leverage = current
        explicit = False

    else:

        leverage = _decimal(requested_leverage)
        explicit = True

    if not Decimal(1) <= leverage <= maximum:
        raise ValueError(
            "IMPERIAL_LEVERAGE_OUT_OF_RANGE"
        )

    result = {
        "leverage": leverage,
        "current": current,
        "maximum": maximum,
        "explicit": explicit,
        "source": row.get("source"),
        "fields": {},
    }

    if explicit and leverage != current:

        margin = client.margin()

        rules = margin.get("crossRules") or {}

        if rules.get("leverageBinding") is not True:
            raise ImperialAPIError(
                "IMPERIAL_CROSS_LEVERAGE_NOT_BINDING"
            )

        result["fields"] = {
            "crossLeverage": float(leverage),

            "crossLeverageSeen": str(
                row["leverage"]
            ),
        }

    return result


def _entry_context(
    client,
    symbol,
    requested_leverage=None,
):

    market = client.market(symbol)

    if market.get("reduceOnly"):
        raise ImperialAPIError(
            "IMPERIAL_MARKET_REDUCE_ONLY"
        )

    profile = client.profile(refresh=True)

    mode = profile.get("marginMode")

    if mode == "unified":

        leverage = _cross_leverage_context(
            client,
            market["symbol"],
            requested_leverage,
        )

        seat = 0

    elif mode == "isolated":

        if requested_leverage is None:
            raise ValueError(
                "IMPERIAL_ISOLATED_LEVERAGE_REQUIRED"
            )

        chosen = _decimal(requested_leverage)

        maximum = _decimal(
            market["maxLeverage"]
        )

        if not Decimal(1) <= chosen <= maximum:
            raise ValueError(
                "IMPERIAL_LEVERAGE_OUT_OF_RANGE"
            )

        leverage = {
            "leverage": chosen,
            "maximum": maximum,
            "fields": {
                "leverage": float(chosen),
            },
        }

        seat = 1

    else:

        raise ImperialAPIError(
            "IMPERIAL_MARGIN_MODE_UNAVAILABLE"
        )

    book = client.book(market["symbol"])

    if book.get("venueReachable") is not True:
        raise ImperialAPIError(
            "IMPERIAL_VENUE_UNREACHABLE"
        )

    halt = book.get("halt") or {}

    if (
        halt.get("halted")
        and not halt.get("warehoused")
        and not halt.get("failover")
    ):

        raise ImperialAPIError(
            "IMPERIAL_MARKET_HALTED"
        )

    stats = book.get("stats") or {}

    mark = _optional_number(
        stats.get("markPrice")
    )

    if mark is None or mark <= 0:
        raise ImperialAPIError(
            "IMPERIAL_MARK_PRICE_UNAVAILABLE"
        )

    return {
        "wallet": client.wallet,
        "profile_index": client.profile_index,
        "market": market,
        "mode": mode,
        "seat": seat,
        "leverage": leverage,
        "mark": mark,
        "best_bid": _optional_number(
            book.get("bestBid")
        ),
        "best_ask": _optional_number(
            book.get("bestAsk")
        ),
    }


def _entry_payload(
    context,
    side,
    quantity,
    price=None,
    slippage_bps=DEFAULT_SLIPPAGE_BPS,
):

    side = str(side).lower()

    if side not in {"buy", "sell"}:
        raise ValueError("INVALID_SIDE")

    market = context["market"]

    quantity = _decimal(quantity)

    lot = _increment(
        market["sizeDecimals"]
    )

    tick = _increment(
        market["priceDecimals"]
    )

    minimum_size = _decimal(
        market["minBaseAmount"]
    )

    minimum_notional = _decimal(
        market["minQuoteAmount"]
    )

    if (
        quantity <= 0
        or quantity < minimum_size
        or quantity % lot != 0
    ):
        raise ValueError(
            "IMPERIAL_INVALID_ORDER_QUANTITY"
        )

    slippage = _decimal(slippage_bps)

    if (
        slippage != slippage.to_integral_value()
        or not 1 <= slippage <= 10000
    ):
        raise ValueError(
            "IMPERIAL_INVALID_SLIPPAGE"
        )

    slippage_bps = int(slippage)

    leverage = context["leverage"]["leverage"]

    mark = context["mark"]

    is_market = price is None

    if is_market:

        size_usd = (
            quantity * mark
            * (
                Decimal(1)
                + slippage / Decimal(10000)
            )
        )

        trigger_price = 0

    else:

        price = _decimal(price)

        if price <= 0 or price % tick != 0:
            raise ValueError(
                "IMPERIAL_INVALID_LIMIT_PRICE"
            )

        size_usd = quantity * price

        if size_usd < minimum_notional:
            raise ValueError(
                "IMPERIAL_BELOW_MINIMUM_NOTIONAL"
            )

        trigger_price = _wire_trigger_price(
            price
        )

    tiers = market.get("marginTiers") or []

    if tiers:

        maximum = max(
            _decimal(row["upToUsd"])
            for row in tiers
        )

        if size_usd > maximum:
            raise ValueError(
                "IMPERIAL_ABOVE_MARKET_SIZE_TIER"
            )

    size_usd_wire = _wire_usd(size_usd)

    # Full margin, not a pre-netted top-up.
    collateral_wire = _wire_usd(
        (
            Decimal(size_usd_wire)
            / USD_SCALE
        ) / leverage
    )

    if not is_market:

        # USD rounding must not introduce another
        # full base-asset lot.

        implied_quantity = (
            Decimal(size_usd_wire)
            / USD_SCALE
            / price
        )

        if implied_quantity >= quantity + lot:
            raise ValueError(
                "IMPERIAL_LIMIT_LOT_ENCODING_AMBIGUOUS"
            )

    payload = {
        "wallet": context["wallet"],
        "profileIndex": context["profile_index"],
        "underwriter": UNDERWRITER,

        "symbol": market["symbol"],

        "side": 0 if side == "buy" else 1,

        "action": 0,

        "orderType": 0 if is_market else 1,

        "triggerCondition": (
            1 if side == "buy" else 0
        ),

        "triggerPrice": trigger_price,

        "marketPrice": _wire_market_price(mark),

        "sizeUsd": size_usd_wire,

        "collateralAmount": collateral_wire,

        "slippageBps": slippage_bps,

        "priority": 0,

        "extraData": {
            "sunriseSeat": context["seat"],
        },

        **context["leverage"]["fields"],
    }

    if is_market:

        payload["sizeBaseLots"] = _wire_integer(
            quantity,
            Decimal(10) ** int(
                market["sizeDecimals"]
            ),
            ROUND_HALF_UP,
        )

        payload["sizeDecimals"] = int(
            market["sizeDecimals"]
        )

    return payload


def _submission_receipt(
    receipt,
    expect_resting=True,
):

    outcome = receipt.get("submissionOutcome")

    code = receipt.get("errorCode")

    order_id = receipt.get("orderPda")

    signature = receipt.get("signature")

    if outcome in {"unknown", "duplicate"}:

        return {
            "status": "uncertain",
            "code": code or str(outcome),
            "order_id": order_id,
            "signature": signature,
        }

    if receipt.get("success") is True:

        if expect_resting and not order_id:

            return {
                "status": "uncertain",
                "code": "IMPERIAL_ORDER_ID_MISSING",
                "signature": signature,
            }

        return {
            "status": "accepted",
            "order_id": order_id,
            "signature": signature,
            "market_fill": receipt.get("marketFill"),
            "close_fill": receipt.get("closeFill"),
        }

    if receipt.get("success") is False:

        return {
            "status": "rejected",
            "code": (
                code
                or "IMPERIAL_ORDER_REJECTED"
            ),
            "message": receipt.get("error"),
        }

    return {
        "status": "uncertain",
        "code": "IMPERIAL_UNRECOGNIZED_RECEIPT",
    }


def _stop_submission(outcome):

    if outcome["status"] == "uncertain":
        return True

    code = outcome.get("code")

    if code in {
        "resting_order_rate_limited",
        "HTTP_429",
        "HTTP_401",
        "InsufficientBalance",
        "InsufficientMargin",
        "RestingEntryNeedsFunds",
        "CrossLeverageChanged",
        "TradingPaused",
        "IMPERIAL_ACCOUNT_NOT_CONFIGURED",
    }:
        return True

    return False



def _checked_submission_report(report):

    if not isinstance(report, dict):

        return {
            "status": "uncertain",
            "code": "IMPERIAL_UNRECOGNIZED_RECEIPT",
        }

    if report.get("status") not in {
        "accepted",
        "rejected",
        "uncertain",
    }:

        return {
            "status": "uncertain",
            "code": "IMPERIAL_UNRECOGNIZED_RECEIPT",
        }

    return dict(report)


def _run_sequential_children(
    children,
    submit,
    persist,
    progress=None,
):

    reports = [
        {
            "index": index,
            "status": "not_attempted",
        }
        for index in range(len(children))
    ]

    # Real wrappers must supply a durable journal.
    # No write is sent before its sending state is
    # recorded.

    persist(reports)

    for index, child in enumerate(children):

        reports[index]["status"] = "sending"

        try:

            persist(reports)

        except Exception:

            reports[index].update({
                "status": "not_attempted",
                "code": "IMPERIAL_JOURNAL_WRITE_FAILED",
            })

            break

        try:

            receipt = submit(child)

            outcome = _checked_submission_report(receipt)

        except ImperialUncertainError as exc:

            outcome = {
                "status": "uncertain",
                "code": exc.code,
                "message": str(exc),
            }

        except ImperialAPIError as exc:

            outcome = {
                "status": "rejected",
                "code": exc.code,
                "message": str(exc),
            }

            if exc.status in {401, 429}:
                outcome["stop"] = True

        except Exception as exc:

            outcome = {
                "status": "uncertain",
                "code": type(exc).__name__,
            }

        reports[index].update(outcome)

        try:

            persist(reports)

        except Exception:

            reports[index]["status"] = "uncertain"

            reports[index]["code"] = (
                "IMPERIAL_RECEIPT_JOURNAL_FAILED"
            )

            break

        if progress is not None:

            try:
                progress(reports)

            except Exception:
                pass

        if (
            outcome.get("stop")
            or _stop_submission(outcome)
        ):
            break

    return reports


# PHASE 3B — Confirmed ladder execution

import json

import hashlib
import fcntl
import os
import time
import inspect
from contextlib import contextmanager

from paths import (
    journal_path,
    open_private_lock,
    atomic_write_text,
)

from plugins.trade.canonical import CanonicalLadderResult
from plugins.trade.ladder_progress import emit_progress


_readonly_execute = execute
_readonly_capabilities = capabilities
_native_ladder_constraints = ladder_constraints


def _account_scope(client):

    return hashlib.sha256(
        (
            str(client.wallet)
            + ":"
            + str(client.profile_index)
        ).encode()
    ).hexdigest()


def _wallet_scope(client):

    return hashlib.sha256(
        str(client.wallet).encode()
    ).hexdigest()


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


def _ladder_context(client, request):

    params = list(
        inspect.signature(
            _entry_context
        ).parameters
    )

    if len(params) < 2:
        raise ValueError(
            "IMPERIAL_INVALID_ENTRY_CONTEXT_CONTRACT"
        )

    if params[1] == "request":

        return _entry_context(
            client, request
        )

    kwargs = {}

    for parameter in (
        "requested_leverage",
        "leverage",
    ):

        if parameter in params:
            kwargs[parameter] = request.get(
                "leverage"
            )
            break

    return _entry_context(
        client,
        request["symbol"],
        **kwargs,
    )


def _context_leverage(context, field="leverage"):

    raw = context["leverage"]

    if isinstance(raw, dict):
        raw = raw[field]

    return Decimal(str(raw))


DEFAULT_ENTRY_LEVERAGE = Decimal("20")


def _leverage_policy(request):

    raw = request.get("leverage")

    text = (
        "" if raw is None
        else str(raw).strip().lower()
    )

    if text == "":
        return "capped_default"

    if text in {"max", "maximum"}:
        return "maximum"

    if text == "current":
        return "current"

    return "explicit"


def _confirmed_context(client, request):

    policy = _leverage_policy(request)

    symbol = request["symbol"]

    if policy == "explicit":

        context = _entry_context(
            client,
            symbol,
            requested_leverage=request["leverage"],
        )

    else:

        context = _entry_context(
            client, symbol
        )

        if policy in {
            "maximum", "capped_default"
        }:

            maximum = _context_leverage(
                context, "maximum"
            )

            target = (
                maximum
                if policy == "maximum"
                else min(
                    DEFAULT_ENTRY_LEVERAGE,
                    maximum,
                )
            )

            current = _context_leverage(
                context, "current"
            )

            if target != current:

                context = _entry_context(
                    client,
                    symbol,
                    requested_leverage=target,
                )

            if _context_leverage(context) != target:

                raise ValueError(
                    "IMPERIAL_MAXIMUM_LEVERAGE_UNAVAILABLE"
                )

    leverage_data = context["leverage"]

    if (
        isinstance(leverage_data, dict)
        and leverage_data.get("current") is not None
        and _context_leverage(context)
        != _context_leverage(context, "current")
    ):

        fields = leverage_data.get("fields") or {}

        if not (
            "crossLeverage" in fields
            and "crossLeverageSeen" in fields
        ):

            raise ValueError(
                "IMPERIAL_CROSS_LEVERAGE_BINDING_UNAVAILABLE"
            )

    return context


def ladder_constraints(request):

    result = dict(
        _native_ladder_constraints(request)
    )

    account = str(
        result["account"]
    ).lower()

    with ImperialClient(account) as client:

        context = _confirmed_context(
            client, request
        )

        result["account_scope"] = (
            _account_scope(client)
        )

        result["selected_leverage"] = str(
            _context_leverage(context)
        )

        leverage_data = context["leverage"]

        if isinstance(leverage_data, dict):

            if leverage_data.get("maximum") is not None:

                result["maximum_leverage"] = str(
                    _context_leverage(
                        context, "maximum"
                    )
                )

            if leverage_data.get("current") is not None:

                result["current_leverage"] = str(
                    _context_leverage(
                        context, "current"
                    )
                )

    result["leverage_policy"] = (
        _leverage_policy(request)
    )

    return result


def _validate_confirmed_children(
    prices, sizes, constraints
):

    if (
        not prices
        or len(prices) != len(sizes)
        or len(prices)
        > int(constraints["maximum_orders"])
    ):
        raise ValueError(
            "IMPERIAL_INVALID_CHILD_COUNT"
        )

    tick = Decimal(
        str(constraints["price_increment"])
    )

    step = Decimal(
        str(constraints["size_increment"])
    )

    min_size = Decimal(
        str(constraints["minimum_size"])
    )

    max_size = Decimal(
        str(constraints["maximum_size"])
    )

    min_notional = Decimal(
        str(constraints["minimum_notional"])
    )

    max_notional = Decimal(
        str(constraints["maximum_notional"])
    )

    max_price = Decimal(
        str(constraints["maximum_limit_price"])
    )

    for raw_price, raw_size in zip(
        prices, sizes
    ):

        price = Decimal(str(raw_price))
        size = Decimal(str(raw_size))

        if (
            not price.is_finite()
            or not size.is_finite()
            or price <= 0
            or size <= 0
        ):
            raise ValueError(
                "IMPERIAL_INVALID_CHILD"
            )

        if price % tick or size % step:
            raise ValueError(
                "IMPERIAL_CHILD_INCREMENT_MISMATCH"
            )

        if not min_size <= size <= max_size:
            raise ValueError(
                "IMPERIAL_CHILD_SIZE_OUT_OF_RANGE"
            )

        if price > max_price:
            raise ValueError(
                "IMPERIAL_CHILD_PRICE_OUT_OF_RANGE"
            )

        if not (
            min_notional
            <= price * size
            <= max_notional
        ):
            raise ValueError(
                "IMPERIAL_CHILD_NOTIONAL_OUT_OF_RANGE"
            )


def _ladder_progress(
    callback, reports, total, status
):

    try:

        emit_progress(
            callback,
            status=status,
            placed=sum(
                row["status"] == "accepted"
                for row in reports
            ),
            total=total,
        )

    except Exception:
        pass


def _await_cross_leverage_binding(
    client, symbol, selected, previous
):

    target = Decimal(str(selected))
    previous = Decimal(str(previous))

    if not (
        target.is_finite()
        and previous.is_finite()
        and target > 0
        and previous > 0
    ):

        raise ValueError(
            "IMPERIAL_INVALID_LEVERAGE_OBSERVATION"
        )

    # The accepted transaction may become visible
    # before the leverage read endpoint catches up.
    # Retry only the authoritative GET, never the order.

    deadline = time.monotonic() + 15.0

    delays = (
        0.0, 0.25, 0.5, 1.0,
        1.5, 2.0, 3.0, 4.0,
    )

    for delay in delays:

        remaining = deadline - time.monotonic()

        if remaining <= 0:
            break

        if delay:

            time.sleep(min(delay, remaining))

        if time.monotonic() >= deadline:
            break

        try:

            observed = _cross_leverage_context(
                client, symbol
            )

            actual = Decimal(
                str(observed["current"])
            )

        except (
            ImperialAPIError,
            ValueError,
            TypeError,
            KeyError,
            ArithmeticError,
        ):

            continue

        if not actual.is_finite() or actual <= 0:
            continue

        if actual == target:

            return str(observed["current"])

        if actual != previous:

            # A third leverage value suggests another
            # change, not merely delayed propagation.

            raise ValueError(
                "IMPERIAL_CROSS_LEVERAGE_CONFLICT"
            )

    raise ValueError(
        "IMPERIAL_LEVERAGE_CONFIRMATION_TIMEOUT"
    )


def _execute_ladder(account, request):

    plan = request.get("confirmed_plan")

    if not isinstance(plan, dict):

        raise ValueError(
            "CONFIRMED_LADDER_PLAN_REQUIRED"
        )

    snapshot = plan["instrument"]

    routed = dict(request, exchange=name)

    prices, sizes = confirmed_futures_children(
        plan,
        routed,
        snapshot,
    )

    if snapshot.get("account") != account:

        raise ValueError(
            "IMPERIAL_CONFIRMED_ACCOUNT_MISMATCH"
        )

    digest = str(
        plan["_confirmation_digest"]
    )

    if not re.fullmatch(
        r"[a-f0-9]{64}", digest
    ):

        raise ValueError(
            "IMPERIAL_INVALID_CONFIRMATION_DIGEST"
        )

    side = str(request["side"]).lower()

    if side not in {"buy", "sell"}:
        raise ValueError("INVALID_SIDE")

    tif = str(
        request.get("time_in_force") or "GTC"
    ).upper()

    if (
        tif != "GTC"
        or plan.get("_imperial_time_in_force")
        != "GTC"
    ):
        raise ValueError(
            "IMPERIAL_UNSUPPORTED_TIME_IN_FORCE"
        )

    with ImperialClient(account) as client:

        scope = _account_scope(client)

        with _execution_lock(
            _wallet_scope(client)
            + "-account.lock"
        ):

            journal = journal_path(
                name,
                scope + "-" + digest + ".json"
            )

            if journal.exists():

                raise ValueError(
                    "IMPERIAL_CONFIRMATION_ALREADY_EXECUTED"
                )

            fresh = ladder_constraints(routed)

            for field in (
                "symbol",
                "account",
                "account_scope",
                "market_id",
                "profile_index",
                "margin_mode",
                "selected_leverage",
                "current_leverage",
                "leverage_policy",
                "price_increment",
                "size_increment",
            ):

                if str(fresh.get(field)) != str(
                    snapshot.get(field)
                ):

                    raise ValueError(
                        "IMPERIAL_CONFIRMED_CONSTRAINT_CHANGED:"
                        + field
                    )

            _validate_confirmed_children(
                prices, sizes, fresh
            )

            context = _confirmed_context(
                client, routed
            )

            if _context_leverage(context) != Decimal(
                fresh["selected_leverage"]
            ):

                raise ValueError(
                    "IMPERIAL_LEVERAGE_CHANGED"
                )

            if fresh.get("current_leverage") is not None:

                if _context_leverage(
                    context, "current"
                ) != Decimal(
                    fresh["current_leverage"]
                ):

                    raise ValueError(
                        "IMPERIAL_CROSS_LEVERAGE_CHANGED"
                    )

            # Encode every child before any submission.
            children = [

                _entry_payload(
                    context,
                    side,
                    Decimal(str(size)),
                    Decimal(str(price)),
                )

                for price, size in zip(
                    prices, sizes
                )
            ]

            record = {
                "exchange": name,
                "account": account,
                "profile_index": client.profile_index,
                "operation": "ladder",
                "symbol": fresh["symbol"],
                "confirmation_digest": digest,
                "selected_leverage": fresh["selected_leverage"],
                "previous_leverage": fresh.get("current_leverage"),
                "leverage_policy": fresh["leverage_policy"],
                "state": "pending",
                "created_at": int(time.time()),
                "children": [
                    {
                        "price": str(price),
                        "size": str(size),
                    }
                    for price, size in zip(
                        prices, sizes
                    )
                ],
            }

            _save_journal(journal, record)

            def persist(reports):

                record["reports"] = reports

                record["updated_at"] = int(
                    time.time()
                )

                _save_journal(journal, record)

            refresh_leverage = False
            leverage_seen = None

            def submit(child):

                nonlocal refresh_leverage
                nonlocal leverage_seen

                payload = dict(child)

                # A successful opening order may have
                # changed the market's leverage setting.
                # Read it again before the next write.

                if refresh_leverage:

                    try:

                        leverage_seen = (
                            _await_cross_leverage_binding(
                                client,
                                fresh["symbol"],
                                fresh["selected_leverage"],
                                payload["crossLeverageSeen"],
                            )
                        )

                    except ValueError as exc:

                        return {
                            "status": "rejected",
                            "code": str(exc),
                            "message": (
                                "Next child was not submitted; "
                                "selected leverage could not "
                                "be safely confirmed."
                            ),
                            "source": "local_validation",
                        }

                    refresh_leverage = False

                if (
                    leverage_seen is not None
                    and "crossLeverageSeen" in payload
                ):

                    payload["crossLeverageSeen"] = (
                        leverage_seen
                    )

                receipt = _post_json(
                    client,
                    "/mobile/orders",
                    payload,
                )

                report = _submission_receipt(
                    receipt,
                    expect_resting=True,
                )

                if (
                    report["status"] == "accepted"
                    and "crossLeverage" in payload
                    and "crossLeverageSeen" in payload
                    and Decimal(
                        str(payload["crossLeverage"])
                    ) != Decimal(
                        str(payload["crossLeverageSeen"])
                    )
                ):

                    refresh_leverage = True

                return report

            def progress(reports):

                _ladder_progress(
                    request.get("on_progress"),
                    reports,
                    len(children),
                    "submitting",
                )

            reports = _run_sequential_children(
                children,
                submit,
                persist,
                progress,
            )

            accepted = [
                index
                for index, row in enumerate(reports)
                if row["status"] == "accepted"
            ]

            rejected = sum(
                row["status"] == "rejected"
                for row in reports
            )

            uncertain = sum(
                row["status"] in {
                    "uncertain", "sending"
                }
                for row in reports
            )

            not_attempted = sum(
                row["status"] == "not_attempted"
                for row in reports
            )

            verified = (
                len(accepted) == len(children)
            )

            first_error = next(
                (
                    row
                    for row in reports
                    if row["status"] in {
                        "rejected", "uncertain"
                    }
                ),
                {},
            )

            reason = str(
                first_error.get("code")
                or first_error.get("error")
                or first_error.get("message")
                or ""
            )

            rate_limited = any(
                "rate_limit" in str(row).lower()
                or str(row.get("http_status")) == "429"
                for row in reports
            )

            result = CanonicalLadderResult(
                symbol=str(request["symbol"]),
                side=side,
                distribution=str(
                    request["distribution"]
                ),
                requested_order_count=len(children),
                submitted_order_count=len(accepted),
                requested_volume=str(
                    request["total_volume"]
                ),
                submitted_volume=str(
                    sum(
                        (
                            Decimal(str(sizes[i]))
                            for i in accepted
                        ),
                        Decimal(0),
                    )
                ),
                batch_count=(
                    len(accepted)
                    + rejected
                    + uncertain
                ),
                verified=verified,
                partial=(
                    not verified
                    and bool(accepted or uncertain)
                ),
                status=(
                    "success" if verified
                    else "unknown" if uncertain
                    else "partial" if accepted
                    else "failed"
                ),
                accepted_child_count=len(accepted),
                rejected_child_count=rejected,
                uncertain_child_count=uncertain,
                not_attempted_child_count=not_attempted,
                child_order_ids=[
                    reports[i]["order_id"]
                    for i in accepted
                    if reports[i].get("order_id")
                ],
                batches=reports,
                rate_limited=rate_limited,
                exchange_reason=reason or None,
            )

            record["reports"] = reports

            record["state"] = (
                "unresolved"
                if uncertain
                else "resolved"
            )

            record["result"] = result.to_dict()

            _save_journal(journal, record)

            _ladder_progress(
                request.get("on_progress"),
                reports,
                len(children),
                "complete" if verified
                else "incomplete",
            )

            if verified:

                return make_success(
                    "ladder",
                    name,
                    account,
                    ladder=result,
                )

            return make_failure(
                "ladder",
                name,
                account,
                "IMPERIAL_LADDER_INCOMPLETE",
                (
                    reason
                    or "Review individual order receipts."
                ),
                ladder=result,
                exchange_reason=reason or None,
            )


def capabilities():

    return list(dict.fromkeys(
        _readonly_capabilities()
        + ["ladder"]
    ))


def execute(request):

    operation = str(
        request.get("operation") or ""
    ).lower()

    account = str(
        request.get("account") or ""
    ).lower()

    if operation != "ladder":

        return _readonly_execute(request)

    try:

        return _execute_ladder(
            account, request
        )

    except ImperialAPIError as exc:

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_API_ERROR",
            str(exc),
        )

    except ValueError as exc:

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_VALIDATION_ERROR",
            str(exc),
        )

    except Exception as exc:

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_EXECUTION_ERROR",
            (
                type(exc).__name__
                + ": Review execution journal "
                  "before retrying."
            ),
        )



# PHASE 3D — Individual order execution

from plugins.trade.canonical import CanonicalOrderResult

_previous_execute = execute
_previous_capabilities = capabilities


def _operation_digest(operation, request):

    request_id = str(
        request.get("request_id")
        or uuid.uuid4().hex
    )

    return hashlib.sha256(
        f"{operation}:{request_id}".encode()
    ).hexdigest()


def _write_operation_journal(
    client, account, operation, digest, payload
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
            "IMPERIAL_CONFIRMATION_ALREADY_EXECUTED"
        )

    record = {
        "exchange": name,
        "account": account,
        "operation": operation,
        "profile_index": client.profile_index,
        "created_at": int(time.time()),
        "state": "pending",
        "confirmation_digest": digest,
        "payload": {
            key: value
            for key, value in payload.items()
            if key != "wallet"
        },
    }

    _save_journal(path, record)

    return path, record


def _market_fill_result(fill, payload):

    if not isinstance(fill, dict):

        raise ValueError(
            "IMPERIAL_MARKET_FILL_UNAVAILABLE"
        )

    requested_lots = int(
        payload["sizeBaseLots"]
    )

    decimals = int(
        payload["sizeDecimals"]
    )

    asked = int(fill["askedBaseLots"])
    filled = int(fill["filledBaseLots"])

    if (
        asked != requested_lots
        or int(fill["sizeDecimals"]) != decimals
        or not 0 < filled <= asked
    ):

        raise ValueError(
            "IMPERIAL_MARKET_FILL_MISMATCH"
        )

    scale = Decimal(10) ** decimals

    average_price = (
        Decimal(str(fill["fillPrice"]))
        / Decimal(1_000_000)
    )

    quantity = Decimal(filled) / scale

    if average_price <= 0:

        raise ValueError(
            "IMPERIAL_INVALID_FILL_PRICE"
        )

    if fill.get("capped"):

        recorded_quantity = (
            Decimal(str(fill["recordedUsd"]))
            / Decimal(str(fill["fillPrice"]))
        )

        if not 0 < recorded_quantity <= quantity:

            raise ValueError(
                "IMPERIAL_INVALID_RECORDED_FILL"
            )

        quantity = recorded_quantity

    requested_quantity = (
        Decimal(requested_lots) / scale
    )

    complete = (
        quantity == requested_quantity
        and not fill.get("partial")
        and not fill.get("capped")
    )

    return quantity, average_price, complete


def _execute_single(
    client, account, operation, request
):

    side = str(
        request.get("side") or ""
    ).lower()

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

    if kind not in {"limit", "market"}:

        raise ValueError(
            "IMPERIAL_INVALID_ORDER_TYPE"
        )

    reducing = request.get(
        "reduce_only",
        request.get("reduceOnly", False)
    )

    if str(reducing).lower() not in {
        "false", "0", "none", ""
    }:

        raise ValueError(
            "IMPERIAL_USE_POSITION_CLOSE_OPERATION"
        )

    raw_volume = (
        request.get("volume")
        or request.get("size")
        or request.get("quantity")
    )

    try:

        quantity = Decimal(str(raw_volume))

    except Exception:

        raise ValueError(
            "IMPERIAL_INVALID_ORDER_QUANTITY"
        )

    if not quantity.is_finite() or quantity <= 0:

        raise ValueError(
            "IMPERIAL_INVALID_ORDER_QUANTITY"
        )

    price = None

    if kind == "limit":

        price = Decimal(str(request["price"]))

        if not price.is_finite() or price <= 0:

            raise ValueError(
                "IMPERIAL_INVALID_LIMIT_PRICE"
            )

        if str(
            request.get("time_in_force") or "GTC"
        ).upper() != "GTC":

            raise ValueError(
                "IMPERIAL_UNSUPPORTED_TIME_IN_FORCE"
            )

    digest = _operation_digest(
        operation, request
    )

    context = _confirmed_context(
        client, request
    )

    payload = _entry_payload(
        context,
        side,
        quantity,
        price,
        slippage_bps=int(
            request.get("slippage_bps", 50)
        ),
    )

    path, record = _write_operation_journal(
        client,
        account,
        operation,
        digest,
        payload,
    )

    record["selected_leverage"] = str(
        _context_leverage(context)
    )

    def persist(reports):

        record["reports"] = reports

        record["updated_at"] = int(
            time.time()
        )

        _save_journal(path, record)

    def submit(child):

        receipt = _post_json(
            client,
            "/mobile/orders",
            child,
        )

        report = _submission_receipt(
            receipt,
            expect_resting=(kind == "limit"),
        )

        if receipt.get("marketFill") is not None:

            report["market_fill"] = (
                receipt["marketFill"]
            )

        return report

    reports = _run_sequential_children(
        [payload],
        submit,
        persist,
    )

    report = reports[0]

    status = report["status"]

    submitted_volume = Decimal(0)
    submitted_price = Decimal(0)
    verified = False

    if status == "accepted":

        if kind == "limit":

            submitted_volume = quantity
            submitted_price = price

            verified = bool(
                report.get("order_id")
            )

            if not verified:
                status = "unknown"

        else:

            evidence = _usd_market_fill(
                client,
                report,
                payload,
            )

            if evidence is not None:

                report["usd_market_fill"] = evidence

                submitted_volume = Decimal(
                    evidence["quantity"]
                )

                submitted_price = Decimal(
                    evidence["price"]
                )

                verified = evidence["notional_verified"]

                status = (
                    "filled"
                    if verified
                    else "partial"
                )

            else:

                status = "unknown"

    elif status in {"uncertain", "sending"}:

        status = "unknown"

    result = CanonicalOrderResult(
        symbol=str(request["symbol"]),
        side=side,
        order_type=kind,
        requested_volume=format(quantity, "f"),
        requested_price=format(
            price or Decimal(0), "f"
        ),
        submitted_volume=format(
            submitted_volume, "f"
        ),
        submitted_price=format(
            submitted_price, "f"
        ),
        verified=verified,
        status=status,
        exchange_order_id=report.get("order_id"),
    )

    record["report"] = report

    record["state"] = (
        "unresolved"
        if status == "unknown"
        else "resolved"
    )

    record["result"] = result.to_dict()

    _save_journal(path, record)

    data = {
        "report": report,
        "selected_leverage": str(
            _context_leverage(context)
        ),
    }

    if verified:

        return make_success(
            operation,
            name,
            account,
            order=result,
            data=data,
        )

    reason = str(
        report.get("code")
        or report.get("message")
        or (
            "IMPERIAL_PARTIAL_MARKET_FILL"
            if status == "partial"
            else "IMPERIAL_ORDER_NOT_FULLY_VERIFIED"
        )
    )

    return make_failure(
        operation,
        name,
        account,
        "IMPERIAL_ORDER_INCOMPLETE",
        reason,
        order=result,
        exchange_reason=reason,
        data=data,
    )


def capabilities():

    return list(dict.fromkeys(
        _previous_capabilities()
        + ["new_order", "market_order"]
    ))


def execute(request):

    operation = str(
        request.get("operation") or ""
    ).lower()

    account = str(
        request.get("account") or ""
    ).lower()

    if operation in {
        "ladder", "new_order", "market_order"
    } and request.get("dry_run", False) is not False:

        return make_failure(
            operation,
            name,
            account,
            "DRY_RUN_UNSUPPORTED",
            "Production simulation is unsupported.",
        )

    if operation not in {
        "new_order", "market_order"
    }:

        return _previous_execute(request)

    try:

        with ImperialClient(account) as client:

            with _execution_lock(
                _wallet_scope(client)
                + "-account.lock"
            ):

                return _execute_single(
                    client,
                    account,
                    operation,
                    request,
                )

    except ImperialAPIError as exc:

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_API_ERROR",
            str(exc),
        )

    except ValueError as exc:

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_VALIDATION_ERROR",
            str(exc),
        )

    except Exception as exc:

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_EXECUTION_ERROR",
            (
                type(exc).__name__
                + ": Review execution journal "
                  "before retrying."
            ),
        )



# PHASE 3E — Exact order cancellation

from plugins.trade.canonical import CanonicalCancelGroupResult


def _cancel_active_ids(read_active):

    rows = read_active()

    if not isinstance(
        rows, (list, tuple, set, frozenset)
    ):

        raise ValueError(
            "IMPERIAL_ACTIVE_ORDER_READ_UNAVAILABLE"
        )

    return set(str(value) for value in rows)


def _cancel_exact_ids(
    client,
    account,
    operation,
    request,
    target_ids,
    read_active,
):

    targets = list(dict.fromkeys(
        str(value)
        for value in target_ids
    ))

    if not targets:

        raise ValueError(
            "IMPERIAL_CANCEL_TARGETS_REQUIRED"
        )

    for order_id in targets:

        if not re.fullmatch(
            r"[1-9A-HJ-NP-Za-km-z]{32,44}",
            order_id,
        ):

            raise ValueError(
                "IMPERIAL_INVALID_ORDER_PDA"
            )

    digest = _operation_digest(
        operation, request
    )

    with _execution_lock(
        _wallet_scope(client)
        + "-account.lock"
    ):

        active_before = _cancel_active_ids(
            read_active
        )

        to_send = [
            order_id
            for order_id in targets
            if order_id in active_before
        ]

        path, record = _write_operation_journal(
            client,
            account,
            operation,
            digest,
            {
                "target_order_ids": targets,
            },
        )

        record["submission_order_ids"] = to_send

        record["already_absent"] = [
            order_id
            for order_id in targets
            if order_id not in active_before
        ]

        def persist(reports):

            record["reports"] = reports

            record["updated_at"] = int(
                time.time()
            )

            _save_journal(path, record)

        def submit(order_id):

            receipt = _post_json(
                client,
                "/mobile/orders/cancel",
                {
                    "wallet": client.wallet,
                    "profileIndex": client.profile_index,
                    "orderPda": order_id,
                    "cascadeChildren": True,
                },
            )

            report = _submission_receipt(
                receipt,
                expect_resting=False,
            )

            report["target_order_id"] = order_id

            # A native cancel no-op is not proof
            # that this request cancelled an order.

            if (
                receipt.get("status")
                and report["status"] == "accepted"
            ):

                report["status"] = "rejected"

                report["code"] = (
                    receipt.get("errorCode")
                    or "IMPERIAL_CANCEL_NOOP"
                )

                report["native_status"] = (
                    receipt["status"]
                )

            report["cancelled_child_order_ids"] = (
                receipt.get(
                    "cancelledChildOrderPdas"
                ) or []
            )

            return report

        reports = _run_sequential_children(
            to_send,
            submit,
            persist,
        )

        for index, report in enumerate(reports):

            report["target_order_id"] = (
                to_send[index]
            )

        acknowledged = {
            to_send[index]
            for index, report in enumerate(reports)
            if report["status"] == "accepted"
        }

        read_ok = True

        try:

            active_after = _cancel_active_ids(
                read_active
            )

        except Exception:

            read_ok = False

            # Do not claim that an order disappeared
            # when the verification read failed.

            active_after = set(targets)

        absent = (
            set(targets) - active_after
            if read_ok
            else set()
        )

        remaining = set(targets) - absent

        cancelled = acknowledged & absent

        verified = (
            read_ok
            and not remaining
        )

        uncertain = sum(
            report["status"] in {
                "uncertain", "sending"
            }
            for report in reports
        )

        rate_limited = any(
            "rate_limit" in str(
                report.get("code", "")
            ).lower()
            for report in reports
        )

        reason = None

        if not verified:

            if not read_ok:

                reason = (
                    "IMPERIAL_CANCEL_RECONCILIATION_UNAVAILABLE"
                )

            else:

                reason = next(
                    (
                        str(report["code"])
                        for report in reports
                        if report.get("code")
                    ),
                    "IMPERIAL_ORDERS_STILL_ACTIVE",
                )

        result = CanonicalCancelGroupResult(
            symbol=str(request.get("symbol") or ""),
            side=str(request.get("side") or "all"),

            targeted_order_count=len(targets),
            cancelled_order_count=len(cancelled),

            confirmed_absent_count=len(absent),
            remaining_target_count=len(remaining),

            requested_cancel_count=len(targets),
            verified_cancel_count=len(cancelled),

            verified=verified,

            partial=(
                not verified
                and bool(absent)
            ),

            status=(
                "success" if verified
                else "unknown" if uncertain or not read_ok
                else "partial" if absent
                else "failed"
            ),

            batch_count=sum(
                report["status"] != "not_attempted"
                for report in reports
            ),

            batches=reports,
            rate_limited=rate_limited,
            exchange_reason=reason,
        )

        record["reports"] = reports

        record["state"] = (
            "unresolved"
            if not read_ok or (
                uncertain and remaining
            )
            else "resolved"
        )

        record["result"] = result.to_dict()

        _save_journal(path, record)

        data = {
            "acknowledged_order_ids": sorted(acknowledged),
            "cancelled_order_ids": sorted(cancelled),
            "confirmed_absent_order_ids": sorted(absent),
            "remaining_order_ids": sorted(remaining),
            "reconciliation_available": read_ok,
        }

        if verified:

            return make_success(
                operation,
                name,
                account,
                cancel_group=result,
                data=data,
            )

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_CANCEL_INCOMPLETE",
            reason,
            cancel_group=result,
            exchange_reason=reason,
            data=data,
        )



# PHASE 3E.2 — Canonical cancellation routing

from pathlib import Path

_pre_cancel_execute = execute
_pre_cancel_capabilities = capabilities






def _active_cancel_ids(client):

    # Verify required account-read coverage
    # before trusting the paginated active list.

    client.orders_response()

    rows = client.active_orders()

    ids = set()

    for row in rows:

        if (
            row.get("profileIndex")
            != client.profile_index
        ):

            raise ValueError(
                "IMPERIAL_ORDER_PROFILE_MISMATCH"
            )

        if row.get("wallet") not in {
            None, client.wallet
        }:

            raise ValueError(
                "IMPERIAL_ORDER_WALLET_MISMATCH"
            )

        oid = row.get("orderPda")

        if not oid or oid in ids:

            raise ValueError(
                "IMPERIAL_INVALID_ACTIVE_ORDER_ID"
            )

        ids.add(oid)

    return ids


def _cancel_symbol_matches(group, symbol):

    displayed = str(
        group.get("symbol") or ""
    )

    native = str(
        group.get("exchange_instrument") or ""
    )

    if symbol in {displayed, native}:

        return True

    if (
        displayed.startswith("MINT:")
        or symbol.startswith("MINT:")
    ):

        return False

    return displayed.upper() == symbol.upper()


def _cancel_kind_matches(group, kind):

    classification = str(
        group.get("classification") or ""
    ).lower()

    display = str(
        group.get("display_type") or ""
    ).lower()

    if kind == "all":
        return True

    if kind in {
        "tp",
        "take_profit",
        "take_profit_market",
    }:

        return classification == "take_profit"

    if kind in {
        "sl",
        "stop_loss",
        "stop_market",
    }:

        return classification == "stop_loss"

    if kind == "limit":

        return (
            display == "limit"
            or classification == "entry_limit"
        )

    if kind == "market":

        return display == "market"

    return classification == kind


def _select_cancel_ids(
    groups,
    active_ids,
    request,
):

    symbol = str(
        request.get("symbol") or ""
    ).strip()

    side = str(
        request.get("side") or ""
    ).lower()

    kind = str(
        request.get("order_type") or ""
    ).lower()

    if (
        not symbol
        or side not in {
            "buy", "sell", "all"
        }
        or not kind
    ):

        raise ValueError(
            "IMPERIAL_EXACT_CANCEL_SCOPE_REQUIRED"
        )

    matching = {}
    observed = set()
    unresolved = False

    for group in groups:

        ids = group.get("order_ids") or []

        group_side = str(
            group.get("side") or ""
        ).lower()

        group_side = {
            "long": "buy",
            "short": "sell",
        }.get(group_side, group_side)

        for oid in ids:

            oid = str(oid)

            if oid in observed:

                raise ValueError(
                    "IMPERIAL_AMBIGUOUS_CANCEL_ORDER_ID"
                )

            observed.add(oid)

        if (
            side != "all"
            and group_side != side
        ):

            continue

        if not _cancel_kind_matches(
            group, kind
        ):

            continue

        if not _cancel_symbol_matches(
            group, symbol
        ):

            if str(
                group.get("symbol") or ""
            ).startswith("MINT:"):

                unresolved = True

            continue

        if (
            group.get("order_count", 0)
            and not ids
        ):

            raise ValueError(
                "IMPERIAL_CANCEL_ORDER_IDS_UNAVAILABLE"
            )

        for oid in ids:

            oid = str(oid)

            if oid in active_ids:

                matching[oid] = group

    if not set(active_ids).issubset(observed):

        raise ValueError(
            "IMPERIAL_CANCEL_SNAPSHOT_CHANGED"
        )

    selected = request.get("order_ids")

    if selected is not None:

        if not isinstance(
            selected, (list, tuple)
        ):

            raise ValueError(
                "IMPERIAL_INVALID_CANCEL_IDS"
            )

        ids = list(dict.fromkeys(
            str(value) for value in selected
        ))

        for oid in ids:

            if (
                oid in active_ids
                and oid not in matching
            ):

                raise ValueError(
                    "IMPERIAL_CANCEL_SCOPE_MISMATCH"
                )

        return ids

    if unresolved:

        raise ValueError(
            "IMPERIAL_UNRESOLVED_MARKET_CANCEL_SCOPE"
        )

    if kind == "limit" and len({
        group.get("classification")
        for group in matching.values()
    }) > 1:

        raise ValueError(
            "IMPERIAL_AMBIGUOUS_LIMIT_CANCEL_GROUP"
        )

    if symbol.startswith("MINT:") and len({
        group.get("exchange_instrument")
        for group in matching.values()
    }) > 1:

        raise ValueError(
            "IMPERIAL_AMBIGUOUS_MARKET_MINT"
        )

    return list(matching)


def _execute_cancel_group(
    client, account, operation, request
):

    response = _readonly_execute({
        "exchange": name,
        "account": account,
        "operation": "positions_orders",
    })

    if not isinstance(response, dict):

        response = response.to_dict()

    if not response.get("success"):

        raise ValueError(
            "IMPERIAL_CANCEL_ORDER_GROUPS_UNAVAILABLE"
        )

    groups = response.get("order_groups")

    if not isinstance(groups, list):

        raise ValueError(
            "IMPERIAL_INVALID_CANCEL_ORDER_GROUPS"
        )

    routed = dict(request)

    requested = str(
        routed.get("symbol") or ""
    )

    if not any(
        _cancel_symbol_matches(group, requested)
        for group in groups
    ):

        routed["symbol"] = client.market(
            requested
        )["symbol"]

    active = _active_cancel_ids(client)

    targets = _select_cancel_ids(
        groups,
        active,
        routed,
    )

    if not targets:

        return make_success(
            operation,
            name,
            account,
            cancel_group=CanonicalCancelGroupResult(
                symbol=str(request["symbol"]),
                side=str(request["side"]),
                targeted_order_count=0,
                cancelled_order_count=0,
                confirmed_absent_count=0,
                remaining_target_count=0,
                verified=True,
                status="success",
            ),
        )

    return _cancel_exact_ids(
        client,
        account,
        operation,
        routed,
        targets,
        lambda: _active_cancel_ids(client),
    )


def capabilities():

    return list(dict.fromkeys(
        _pre_cancel_capabilities()
        + [
            "cancel_orders",
            "cancel_order_group",
        ]
    ))


def execute(request):

    operation = str(
        request.get("operation") or ""
    ).lower()

    account = str(
        request.get("account") or ""
    ).lower()

    if operation not in {
        "cancel_orders",
        "cancel_order_group",
    }:

        return _pre_cancel_execute(request)

    if request.get(
        "dry_run", False
    ) is not False:

        return make_failure(
            operation,
            name,
            account,
            "DRY_RUN_UNSUPPORTED",
            "Simulation is unsupported.",
        )

    try:

        with ImperialClient(account) as client:

            return _execute_cancel_group(
                client,
                account,
                operation,
                request,
            )

    except ImperialAPIError as exc:

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_API_ERROR",
            str(exc),
        )

    except ValueError as exc:

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_VALIDATION_ERROR",
            str(exc),
        )

    except Exception as exc:

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_CANCEL_ERROR",
            (
                type(exc).__name__
                + ": Review execution journal."
            ),
        )



# PHASE 3F.1 — Native position exits

from plugins.trade.canonical import (
    CanonicalPositionActionResult,
)


def _exit_integer(value, minimum, maximum):

    try:
        number = Decimal(str(value))
    except Exception:
        raise ValueError("IMPERIAL_INVALID_INTEGER")

    if (
        not number.is_finite()
        or number != number.to_integral_value()
        or number < minimum
        or number > maximum
    ):
        raise ValueError("IMPERIAL_INVALID_INTEGER")

    return int(number)


def _exit_position_identity(client, row):

    if (
        row.get("profileIndex")
        != client.profile_index
        or row.get("wallet") != client.wallet
        or str(row.get("status")).lower() != "open"
    ):
        raise ValueError(
            "IMPERIAL_POSITION_SCOPE_MISMATCH"
        )

    if str(
        row.get("underwriter")
    ).lower() not in {
        "sunrise", "armada", "7"
    }:
        raise ValueError(
            "IMPERIAL_POSITION_VENUE_UNSUPPORTED"
        )

    direction = str(
        row.get("side") or ""
    ).lower()

    if direction not in {"long", "short"}:
        raise ValueError(
            "IMPERIAL_UNKNOWN_POSITION_SIDE"
        )

    lifecycle = str(row.get("id") or "")

    try:
        uuid.UUID(lifecycle)
    except Exception:
        raise ValueError(
            "IMPERIAL_POSITION_LIFECYCLE_UNAVAILABLE"
        )

    epoch = _exit_integer(
        row.get("openingSlot"),
        1,
        2**63 - 1,
    )

    seat = row.get("sunriseSeat")

    if row.get("sunriseMarginSeat") is not None:

        raise ValueError(
            "IMPERIAL_ISOLATED_EXIT_SEAT_NOT_QUALIFIED"
        )

    if seat is None:

        if client.profile().get(
            "marginMode"
        ) != "unified":

            raise ValueError(
                "IMPERIAL_CROSS_SEAT_NOT_VERIFIED"
            )

        seat = 0

    seat = _exit_integer(seat, 0, 3)

    if seat not in {0, 3}:

        raise ValueError(
            "IMPERIAL_ISOLATED_EXIT_SEAT_NOT_QUALIFIED"
        )

    symbol = str(row.get("asset") or "")

    if not symbol:
        raise ValueError(
            "IMPERIAL_POSITION_SYMBOL_UNAVAILABLE"
        )

    return {
        "symbol": symbol,
        "direction": direction,
        "lifecycle": lifecycle,
        "epoch": epoch,
        "seat": seat,
    }



def _native_exit_size_usd(row, bps):

    from decimal import Decimal, ROUND_CEILING

    notional = Decimal(str(row["sizeUsd"]))
    fraction = Decimal(str(bps)) / Decimal(10000)

    if not notional.is_finite() or notional <= 0:

        raise ValueError(
            "IMPERIAL_INVALID_POSITION_NOTIONAL"
        )

    if not Decimal(0) < fraction <= Decimal(1):

        raise ValueError(
            "IMPERIAL_INVALID_CLOSE_FRACTION"
        )

    wire = int(
        (
            notional * fraction * Decimal(1000000)
        ).to_integral_value(
            rounding=ROUND_CEILING
        )
    )

    if not 0 < wire <= 2**63 - 1:

        raise ValueError(
            "IMPERIAL_INVALID_EXIT_WIRE_SIZE"
        )

    return wire


def _exit_payload(
    client,
    row,
    close_bps=10000,
    role=None,
    trigger_price=None,
    slippage_bps=50,
):

    identity = _exit_position_identity(
        client, row
    )

    bps = _exit_integer(
        close_bps, 1, 10000
    )

    slippage = _exit_integer(
        slippage_bps, 1, 10000
    )

    market = client.market(
        identity["symbol"]
    )

    mark = _optional_number(
        market.get("markPrice")
    )

    if (
        mark is None
        or not mark.is_finite()
        or mark <= 0
    ):
        raise ValueError(
            "IMPERIAL_EXIT_MARK_UNAVAILABLE"
        )

    mark_wire = _exit_integer(
        (mark * Decimal(1_000_000))
        .to_integral_value(
            rounding=ROUND_HALF_UP
        ),
        1,
        2**63 - 1,
    )

    extra = {
        "sunriseSeat": identity["seat"],
        "sunrisePositionEpoch": identity["epoch"],
    }

    payload = {
        "wallet": client.wallet,
        "profileIndex": client.profile_index,
        "symbol": market["symbol"],
        "underwriter": 7,
        "side": (
            0 if identity["direction"] == "long"
            else 1
        ),
        "action": 1,
        "orderType": 0,
        "sizeUsd": _native_exit_size_usd(row, bps),
        "closeBps": bps,
        "collateralAmount": 0,
        "marketPrice": mark_wire,
        "triggerPrice": 0,
        "triggerCondition": 0,
        "slippageBps": slippage,
        "priority": 0,
        "fundingStatus": 0,
        "extraData": extra,
    }

    if role is None:

        if trigger_price is not None:
            raise ValueError(
                "IMPERIAL_UNEXPECTED_TRIGGER_PRICE"
            )

        return payload

    if role not in {"tp", "sl"}:
        raise ValueError(
            "IMPERIAL_INVALID_PROTECTION_ROLE"
        )

    price = _optional_number(trigger_price)

    if (
        price is None
        or not price.is_finite()
        or price <= 0
    ):
        raise ValueError(
            "IMPERIAL_INVALID_PROTECTION_PRICE"
        )

    tick = _increment(
        market["priceDecimals"]
    )

    if price % tick != 0:

        raise ValueError(
            "IMPERIAL_PROTECTION_PRICE_NOT_ON_TICK"
        )

    trigger = _exit_integer(
        price * Decimal(1_000_000_000),
        1,
        2**63 - 1,
    )

    above = (
        (
            identity["direction"] == "long"
            and role == "tp"
        )
        or (
            identity["direction"] == "short"
            and role == "sl"
        )
    )

    payload["orderType"] = 2
    payload["triggerPrice"] = trigger
    payload["triggerCondition"] = (
        0 if above else 1
    )

    extra["closeRole"] = role

    return payload



# PHASE 3F.2 — Canonical position execution

_pre_position_execute = execute
_pre_position_capabilities = capabilities


def _target_exit_position(client, request):

    symbol = client.market(
        request["symbol"]
    )["symbol"]

    direction = str(
        request.get("side") or ""
    ).lower()

    direction = {
        "buy": "long",
        "sell": "short",
    }.get(direction, direction)

    if direction not in {"long", "short"}:

        raise ValueError(
            "IMPERIAL_POSITION_SIDE_REQUIRED"
        )

    rows = [
        row for row in _verified_positions(client)
        if row.get("asset") == symbol
        and str(row.get("side")).lower() == direction
    ]

    if len(rows) != 1:

        raise ValueError(
            "IMPERIAL_POSITION_NOT_FOUND"
            if not rows
            else "IMPERIAL_AMBIGUOUS_POSITION"
        )

    row = rows[0]

    _exit_position_identity(client, row)

    expected = request.get(
        "expected_position_size"
    )

    if expected is not None:

        if _optional_number(expected) != (
            _position_quantity(client, row)
        ):

            raise ValueError(
                "IMPERIAL_POSITION_SIZE_CHANGED"
            )

    return row


def _requested_close_bps(request):

    bps = request.get("close_bps")
    percent = request.get("close_percent")

    if bps is not None and percent is not None:

        raise ValueError(
            "IMPERIAL_AMBIGUOUS_CLOSE_PERCENTAGE"
        )

    if percent is not None:

        percent = _optional_number(percent)

        if percent is None:

            raise ValueError(
                "IMPERIAL_INVALID_CLOSE_PERCENTAGE"
            )

        bps = percent * Decimal(100)

    if bps is None:
        bps = 10000

    return _exit_integer(
        bps, 1, 10000
    )


def _exit_submit(
    client,
    account,
    operation,
    request,
    endpoint,
    payload,
    identity,
    expect_resting=False,
):

    digest = _operation_digest(
        operation, request
    )

    path, record = _write_operation_journal(
        client,
        account,
        operation,
        digest,
        {
            "endpoint": endpoint,
            "payload": payload,
            "position_lifecycle": identity["lifecycle"],
            "position_epoch": identity["epoch"],
        },
    )

    def persist(reports):

        record["reports"] = reports
        record["updated_at"] = int(time.time())

        _save_journal(path, record)

    def submit(child):

        receipt = _post_json(
            client,
            endpoint,
            child,
        )

        report = _submission_receipt(
            receipt,
            expect_resting=expect_resting,
        )

        if (
            endpoint == "/mobile/orders/cancel"
            and report["status"] == "accepted"
            and receipt.get("status")
        ):

            report["status"] = "rejected"

            report["code"] = (
                receipt.get("errorCode")
                or "IMPERIAL_CANCEL_NOOP"
            )

        return report

    reports = _run_sequential_children(
        [payload],
        submit,
        persist,
    )

    return path, record, reports[0]


def _finish_exit(
    path, record, result, report
):

    record["report"] = report

    record["result"] = result.to_dict()

    record["state"] = (
        "resolved"
        if result.verified
        or report.get("status") == "rejected"
        else "unresolved"
    )

    _save_journal(path, record)


def _exit_poll(reader, predicate, attempts=6):

    last = None

    for index in range(attempts):

        try:

            last = reader()

            if predicate(last):
                return True, last

        except (
            ImperialAPIError,
            ValueError,
            KeyError,
            ArithmeticError,
        ):

            last = None

        if index + 1 < attempts:
            time.sleep(0.5)

    return False, last


def _exit_lifecycle_row(client, identity):

    rows = _verified_positions(client)

    matches = [
        row for row in rows
        if str(row.get("id")) == identity["lifecycle"]
    ]

    if len(matches) > 1:

        raise ValueError(
            "IMPERIAL_AMBIGUOUS_POSITION_LIFECYCLE"
        )

    if not matches:
        return None

    row = matches[0]

    if _exit_position_identity(
        client, row
    ) != identity:

        raise ValueError(
            "IMPERIAL_POSITION_LIFECYCLE_CHANGED"
        )

    return row


def _close_fill_evidence(report, identity):

    fill = report.get("close_fill")

    if not isinstance(fill, dict):
        return None

    if (
        fill.get("asset") != identity["symbol"]
        or fill.get("side") != identity["direction"]
        or not isinstance(
            fill.get("fullyClosed"), bool
        )
    ):
        return None

    size = _optional_number(
        fill.get("sizeClosedBase")
    )

    price = _optional_number(
        fill.get("exitPrice")
    )

    if (
        size is None or size <= 0
        or price is None or price <= 0
    ):
        return None

    return {
        "size": size,
        "price": price,
        "fully_closed": fill["fullyClosed"],
    }


def _execute_close(client, account, request):

    operation = "close_position"

    with _execution_lock(
        _wallet_scope(client) + "-account.lock"
    ):

        row = _target_exit_position(
            client, request
        )

        identity = _exit_position_identity(
            client, row
        )

        bps = _requested_close_bps(request)

        before = _position_quantity(
            client, row
        )

        if before <= 0:

            raise ValueError(
                "IMPERIAL_POSITION_SIZE_UNAVAILABLE"
            )

        client.markets(refresh=True)

        payload = _exit_payload(
            client,
            row,
            close_bps=bps,
            slippage_bps=request.get(
                "slippage_bps", 50
            ),
        )

        step = _increment(
            client.market(
                identity["symbol"]
            )["sizeDecimals"]
        )

        path, record, report = _exit_submit(
            client,
            account,
            operation,
            request,
            "/mobile/orders",
            payload,
            identity,
        )

        fill = _close_fill_evidence(
            report, identity
        )

        expected_closed = (
            before * Decimal(bps)
            / Decimal(10000)
        )

        def read_remaining():

            current = _exit_lifecycle_row(
                client, identity
            )

            return {
                "present": current is not None,
                "size": (
                    _position_quantity(client, current)
                    if current is not None
                    else Decimal(0)
                ),
            }

        def verify(state):

            if (
                report["status"] != "accepted"
                or fill is None
            ):
                return False

            if bps == 10000:

                return (
                    fill["fully_closed"]
                    and not state["present"]
                )

            if (
                fill["fully_closed"]
                or not state["present"]
            ):
                return False

            actual_reduction = (
                before - state["size"]
            )

            return (
                actual_reduction > 0
                and abs(
                    fill["size"] - expected_closed
                ) <= step
                and abs(
                    actual_reduction - fill["size"]
                ) <= step
            )

        verified, remaining = _exit_poll(
            read_remaining,
            verify,
            attempts=(
                6 if report["status"] == "accepted"
                else 1
            ),
        )

        status = (
            "success" if verified
            else "partial" if fill is not None
            else "failed"
            if report["status"] == "rejected"
            else "unknown"
        )

        result = CanonicalPositionActionResult(
            operation=operation,
            symbol=identity["symbol"],
            verified=verified,
            status=status,
            current_side=identity["direction"],
            current_size=(
                _fmt(remaining["size"])
                if remaining is not None
                else None
            ),
        )

        _finish_exit(
            path, record, result, report
        )

        data = {
            "close_bps": bps,
            "position_lifecycle": identity["lifecycle"],
            "previous_position_size": _fmt(before),
            "report": report,
        }

        if fill is not None:

            data["filled_size"] = _fmt(
                fill["size"]
            )

            data["fill_price"] = _fmt(
                fill["price"]
            )

        if verified:

            return make_success(
                operation,
                name,
                account,
                position_action=result,
                data=data,
            )

        reason = str(
            report.get("code")
            or "IMPERIAL_CLOSE_NOT_VERIFIED"
        )

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_CLOSE_INCOMPLETE",
            reason,
            position_action=result,
            exchange_reason=reason,
            data=data,
        )


def _plain_protection_role(direction, row):

    kind = re.sub(
        r"[^a-z0-9]",
        "",
        str(row.get("orderType") or "").lower(),
    )

    if kind in {"tp", "takeprofit"}:
        return "tp"

    if kind in {"sl", "stoploss"}:
        return "sl"

    if kind in {"2", "stoplimit", "stop"}:

        return _protection_role(
            direction,
            row.get("triggerCondition"),
        )

    return None


def _protection_close_bps(row, summary=None):

    data = row.get("orderData")

    if not isinstance(data, dict):
        data = {}

    candidates = [
        row.get("closeBps"),
        data.get("close_bps"),
        data.get("closeBps"),
        (
            summary.get("closeBps")
            if summary else None
        ),
    ]

    values = {
        _exit_integer(value, 1, 10000)
        for value in candidates
        if value is not None
    }

    if len(values) > 1:

        raise ValueError(
            "IMPERIAL_PROTECTION_SIZE_CONFLICT"
        )

    if values:
        return values.pop()

    if _optional_number(
        row.get("sizeUsd")
    ) == 0:
        return 10000

    return None


def _bound_protection_rows(
    client, position, role
):

    identity = _exit_position_identity(
        client, position
    )

    client.orders_response()

    active = client.active_orders()

    summaries = {}

    summary_rows = position.get(
        "tpslOrders"
    )

    if isinstance(summary_rows, list):

        for row in summary_rows:

            if _plain_protection_role(
                identity["direction"], row
            ) != role:
                continue

            oid = row.get("orderPda")

            if not oid or oid in summaries:

                raise ValueError(
                    "IMPERIAL_PROTECTION_ID_UNAVAILABLE"
                )

            summaries[oid] = row

    result = []
    observed = set()

    for row in active:

        oid = row.get("orderPda")

        if (
            not oid
            or oid in observed
            or row.get("profileIndex")
                != client.profile_index
            or row.get("wallet") != client.wallet
        ):

            raise ValueError(
                "IMPERIAL_INVALID_PROTECTION_SNAPSHOT"
            )

        observed.add(oid)

        if str(
            row.get("action")
        ).lower() not in {
            "1", "decrease", "close", "reduce"
        }:
            continue

        direction = str(
            row.get("side") or ""
        ).lower()

        if direction != identity["direction"]:
            continue

        if _plain_protection_role(
            direction, row
        ) != role:
            continue

        lifecycle = str(
            row.get("lifecycleId") or ""
        )

        if row.get("parentOrderPda"):

            if lifecycle == identity["lifecycle"]:

                raise ValueError(
                    "IMPERIAL_AMBIGUOUS_ATTACHED_PROTECTION"
                )

            # Protect pending entries independently.
            continue

        if lifecycle and (
            lifecycle != identity["lifecycle"]
        ):
            continue

        if not lifecycle:

            symbol, _ = _order_symbol(
                client, row, [position]
            )

            if (
                symbol == identity["symbol"]
                or symbol.startswith("MINT:")
            ):

                raise ValueError(
                    "IMPERIAL_UNBOUND_PROTECTION"
                )

            continue

        if (
            row.get("boundNowhere")
            or row.get("lifecycleOpeningSlot")
                != identity["epoch"]
            or str(
                row.get("underwriter")
            ).lower() not in {
                "sunrise", "armada", "7"
            }
        ):

            raise ValueError(
                "IMPERIAL_PROTECTION_BINDING_MISMATCH"
            )

        if not re.fullmatch(
            r"[1-9A-HJ-NP-Za-km-z]{32,44}",
            str(oid),
        ):

            raise ValueError(
                "IMPERIAL_INVALID_PROTECTION_PDA"
            )

        price = _imperial_order_price(row)

        if price is None or price <= 0:

            raise ValueError(
                "IMPERIAL_PROTECTION_PRICE_UNAVAILABLE"
            )

        result.append({
            "order_id": oid,
            "price": price,
            "close_bps": _protection_close_bps(
                row, summaries.get(oid)
            ),
        })

    if isinstance(summary_rows, list):

        if set(summaries) != {
            item["order_id"] for item in result
        }:

            raise ValueError(
                "IMPERIAL_PROTECTION_SNAPSHOT_CHANGED"
            )

    return result


def _single_full_protection(rows):

    if len(rows) > 1:

        raise ValueError(
            "IMPERIAL_MULTIPLE_POSITION_PROTECTIONS"
        )

    if rows and rows[0]["close_bps"] != 10000:

        raise ValueError(
            "IMPERIAL_FIXED_PROTECTION_REQUIRES_EXACT_MANAGEMENT"
        )

    return rows[0] if rows else None


def _execute_protection(
    client, account, operation, request
):

    role = "tp" if operation == "set_tp" else "sl"

    price = _optional_number(
        request.get("price")
    )

    if (
        price is None
        or not price.is_finite()
        or price < 0
    ):

        raise ValueError(
            "IMPERIAL_INVALID_PROTECTION_PRICE"
        )

    with _execution_lock(
        _wallet_scope(client) + "-account.lock"
    ):

        position = _target_exit_position(
            client, request
        )

        identity = _exit_position_identity(
            client, position
        )

        old = _single_full_protection(
            _bound_protection_rows(
                client, position, role
            )
        )

        existing_id = (
            old["order_id"] if old else None
        )

        current_size = _fmt(
            _position_quantity(client, position)
        )

        unchanged = (
            (old is None and price == 0)
            or (
                old is not None
                and old["price"] == price
            )
        )

        if unchanged:

            return make_success(
                operation,
                name,
                account,
                position_action=CanonicalPositionActionResult(
                    operation=operation,
                    symbol=identity["symbol"],
                    verified=True,
                    price=_fmt(price),
                    removed=price == 0,
                    current_side=identity["direction"],
                    current_size=current_size,
                    exchange_order_id=existing_id,
                ),
                data={"unchanged": True},
            )

        if price == 0:

            endpoint = "/mobile/orders/cancel"

            payload = {
                "wallet": client.wallet,
                "profileIndex": client.profile_index,
                "orderPda": existing_id,
                "cascadeChildren": False,
            }

        else:

            client.markets(refresh=True)

            create = _exit_payload(
                client,
                position,
                close_bps=10000,
                role=role,
                trigger_price=price,
                slippage_bps=request.get(
                    "slippage_bps", 50
                ),
            )

            mark = _optional_number(
                client.market(
                    identity["symbol"]
                ).get("markPrice")
            )

            above = (
                create["triggerCondition"] == 0
            )

            if (
                above and price <= mark
            ) or (
                not above and price >= mark
            ):

                raise ValueError(
                    "IMPERIAL_PROTECTION_ALREADY_TRIGGERED"
                )

            if old:

                endpoint = "/mobile/orders/update"

                payload = {
                    "wallet": client.wallet,
                    "profileIndex": client.profile_index,
                    "orderPda": existing_id,
                    "triggerPrice": create["triggerPrice"],
                }

            else:

                endpoint = "/mobile/orders"

                payload = create

        path, record, report = _exit_submit(
            client,
            account,
            operation,
            request,
            endpoint,
            payload,
            identity,
            expect_resting=(
                endpoint == "/mobile/orders"
            ),
        )

        target_id = (
            existing_id
            or report.get("order_id")
        )

        def read_protection():

            current = _exit_lifecycle_row(
                client, identity
            )

            if current is None:

                raise ValueError(
                    "IMPERIAL_POSITION_NO_LONGER_OPEN"
                )

            return _bound_protection_rows(
                client, current, role
            )

        def verify(rows):

            if report["status"] != "accepted":
                return False

            if price == 0:
                return not rows

            return (
                len(rows) == 1
                and rows[0]["order_id"] == target_id
                and rows[0]["price"] == price
                and rows[0]["close_bps"] == 10000
            )

        verified, final_rows = _exit_poll(
            read_protection,
            verify,
            attempts=(
                6 if report["status"] == "accepted"
                else 1
            ),
        )

        result = CanonicalPositionActionResult(
            operation=operation,
            symbol=identity["symbol"],
            verified=verified,
            price=_fmt(price),
            removed=verified and price == 0,
            status=(
                "success" if verified
                else "failed"
                if report["status"] == "rejected"
                else "unknown"
            ),
            current_side=identity["direction"],
            exchange_order_id=target_id,
        )

        _finish_exit(
            path, record, result, report
        )

        data = {
            "role": role,
            "report": report,
            "position_lifecycle": identity["lifecycle"],
        }

        if verified:

            return make_success(
                operation,
                name,
                account,
                position_action=result,
                data=data,
            )

        reason = str(
            report.get("code")
            or "IMPERIAL_PROTECTION_NOT_VERIFIED"
        )

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_PROTECTION_INCOMPLETE",
            reason,
            position_action=result,
            exchange_reason=reason,
            data=data,
        )


def capabilities():

    return list(dict.fromkeys(
        _pre_position_capabilities()
        + [
            "close_position",
            "set_tp",
            "set_sl",
        ]
    ))


def execute(request):

    operation = str(
        request.get("operation") or ""
    ).lower()

    account = str(
        request.get("account") or ""
    ).lower()

    if operation not in {
        "close_position",
        "set_tp",
        "set_sl",
    }:

        return _pre_position_execute(request)

    if request.get(
        "dry_run", False
    ) is not False:

        return make_failure(
            operation,
            name,
            account,
            "DRY_RUN_UNSUPPORTED",
            "Simulation is unsupported.",
        )

    try:

        with ImperialClient(account) as client:

            if operation == "close_position":

                return _execute_close(
                    client, account, request
                )

            return _execute_protection(
                client,
                account,
                operation,
                request,
            )

    except ImperialAPIError as exc:

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_API_ERROR",
            str(exc),
        )

    except (
        ValueError,
        KeyError,
        ArithmeticError,
    ) as exc:

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_VALIDATION_ERROR",
            str(exc),
        )

    except Exception as exc:

        return make_failure(
            operation,
            name,
            account,
            "IMPERIAL_POSITION_ACTION_ERROR",
            type(exc).__name__
            + ": Review exchange state before retrying.",
        )




# PHASE 4.1 — USD-denominated market opens

_coin_entry_payload = _entry_payload


def _entry_payload(
    context,
    side,
    quantity,
    price=None,
    slippage_bps=50,
):

    from decimal import ROUND_CEILING

    payload = _coin_entry_payload(
        context,
        side,
        quantity,
        price,
        slippage_bps=slippage_bps,
    )

    if (
        payload.get("orderType") != 0
        or payload.get("action") != 0
    ):
        return payload

    previous_notional = Decimal(
        str(payload["sizeUsd"])
    )

    previous_collateral = Decimal(
        str(payload["collateralAmount"])
    )

    # marketPrice already carries the 1e6 USD scale.
    # Convert the user's requested base quantity to
    # native USD notional without the coin-mode
    # upper-slippage notional buffer.

    notional = (
        Decimal(str(quantity))
        * Decimal(str(payload["marketPrice"]))
    ).to_integral_value(
        rounding=ROUND_CEILING
    )

    if (
        notional <= 0
        or notional > 2**63 - 1
        or previous_notional <= 0
    ):

        raise ValueError(
            "IMPERIAL_INVALID_MARKET_NOTIONAL"
        )

    collateral = (
        previous_collateral
        * notional
        / previous_notional
    ).to_integral_value(
        rounding=ROUND_CEILING
    )

    payload["sizeUsd"] = int(notional)

    payload["collateralAmount"] = int(
        collateral
    )

    payload.pop("sizeBaseLots", None)
    payload.pop("sizeDecimals", None)

    return payload


def _matching_usd_market_actions(
    client, rows, payload, signature
):

    symbol = str(payload["symbol"])

    direction = (
        "long" if payload["side"] == 0
        else "short"
    )

    matched = []

    for row in rows:

        if (
            row.get("wallet") != client.wallet
            or row.get("profileIndex")
                != client.profile_index
            or row.get("asset") != symbol
            or row.get("side") != direction
            or str(
                row.get("underwriter")
            ).lower() not in {
                "sunrise", "armada", "7"
            }
        ):
            continue

        actions = [
            action
            for action in (row.get("actions") or [])
            if action.get("actionType") == "increase"
            and action.get("status") == "completed"
        ]

        exact = [
            action for action in actions
            if signature in {
                action.get("tx1Signature"),
                action.get("tx2Signature"),
                action.get("tx3Signature"),
            }
        ]

        if (
            not exact
            and row.get("openingSignature") == signature
        ):

            exact = [
                action for action in actions
                if action.get("sequenceNumber") == 0
            ]

        for action in exact:

            matched.append((row, action))

    if not matched:
        return None

    lifecycles = {
        row.get("id")
        for row, _ in matched
    }

    if (
        len(lifecycles) != 1
        or None in lifecycles
    ):
        return None

    observed_actions = set()

    total_quantity = Decimal(0)
    total_notional = Decimal(0)
    weighted_price = Decimal(0)

    quantity_sources = set()

    for row, action in matched:

        action_id = action.get("id")

        if not action_id or (
            action_id in observed_actions
        ):

            return None

        observed_actions.add(action_id)

        price = _optional_number(
            action.get("entryPrice")
        )

        notional = _optional_number(
            action.get("sizeDelta")
        )

        quantity = _optional_number(
            action.get("sizeDeltaTokens")
        )

        if (
            price is None or price <= 0
            or notional is None or notional <= 0
        ):
            return None

        if quantity is None:

            quantity = notional / price

            quantity_sources.add(
                "derived_from_exchange_fill"
            )

        else:

            quantity_sources.add(
                "native_sizeDeltaTokens"
            )

        if quantity <= 0:
            return None

        total_quantity += quantity
        total_notional += notional
        weighted_price += quantity * price

    if total_quantity <= 0:
        return None

    average_price = (
        weighted_price / total_quantity
    )

    requested_notional = (
        Decimal(str(payload["sizeUsd"]))
        / Decimal(1_000_000)
    )

    step = _increment(
        client.market(symbol)["sizeDecimals"]
    )

    # Allow one native lot of notional rounding.
    # Do not claim exact base-quantity execution.

    tolerance = (
        step * average_price
        + Decimal("0.000001")
    )

    first_row = matched[0][0]

    return {
        "quantity": _fmt(total_quantity),
        "price": _fmt(average_price),
        "filled_notional_usd": _fmt(total_notional),
        "requested_notional_usd": _fmt(
            requested_notional
        ),
        "notional_verified": (
            abs(
                total_notional - requested_notional
            ) <= tolerance
        ),
        "quantity_sources": sorted(
            quantity_sources
        ),
        "lifecycle_id": first_row["id"],
        "opening_slot": first_row.get("openingSlot"),
        "signature": signature,
        "action_ids": sorted(observed_actions),
    }


def _usd_market_fill(client, report, payload):

    signature = report.get("signature")

    if (
        report.get("status") != "accepted"
        or not signature
    ):
        return None

    for attempt in range(6):

        try:

            rows = _verified_positions(
                client
            )

            evidence = (
                _matching_usd_market_actions(
                    client,
                    rows,
                    payload,
                    signature,
                )
            )

            if evidence is not None:
                return evidence

            # History can retain a fill even if the
            # position has already been closed.

            if attempt >= 2:

                history = client.get(
                    "/trades",
                    params={
                        "walletAddress": client.wallet,
                        "accountReadVersion": 1,
                        "limit": 20,
                        "offset": 0,
                    },
                )

                client._account_read(history)

                rows = history.get("dataList")

                if isinstance(rows, list):

                    evidence = (
                        _matching_usd_market_actions(
                            client,
                            rows,
                            payload,
                            signature,
                        )
                    )

                    if evidence is not None:
                        return evidence

        except (
            ImperialAPIError,
            ValueError,
            KeyError,
            ArithmeticError,
            TypeError,
        ):
            pass

        if attempt < 5:
            time.sleep(0.75)

    return None
