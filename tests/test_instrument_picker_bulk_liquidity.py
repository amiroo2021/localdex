from types import SimpleNamespace

import pytest

from plugins.trade.instrument_picker import (
    build_priced_candidates,
)


class Desk:
    def __init__(self, rows, tickers, stale=()):
        self.rows = rows
        self.tickers = tickers
        self.stale = stale
        self.requests = []

    def capabilities(self, exchange):
        return ["list_instruments", "get_tickers"]

    def execute(self, request):
        self.requests.append(request)

        result = SimpleNamespace(
            success=True,
            operation=request["operation"],
            exchange=request["exchange"],
            account=request["account"],
        )

        if request["operation"] == "list_instruments":
            result.data = {"instruments": self.rows}

        elif request["operation"] == "get_tickers":
            result.tickers_batch = {
                "tickers": self.tickers,
                "stale_symbols": self.stale,
            }

        else:
            raise AssertionError(request["operation"])

        return result


def market(symbol):
    return {
        "instrument": symbol,
        "market_type": "perp",
        "price": "100",
    }


def ticker(symbol, oi, volume):
    return {
        "symbol": symbol,
        "native_symbol": symbol,
        "market_type": "perp",
        "quote": "USDC",
        "mark_price": "100",
        "open_interest": oi,
        "volume_24h_quote": volume,
    }


def pick(desk, exchange, **kwargs):
    return build_priced_candidates(
        desk, exchange, "test", "GOLD",
        **kwargs,
    )


@pytest.mark.parametrize("exchange", [
    "apex", "edgex", "lighter", "rise"
])
def test_volume_fallback(exchange):
    desk = Desk(
        [
            market("A:GOLD"),
            market("B:GOLD"),
            market("C:GOLD"),
        ],
        {
            "A:GOLD": ticker("A:GOLD", "5", "100"),
            "B:GOLD": ticker("B:GOLD", "4", "200"),
            "C:GOLD": ticker("C:GOLD", "0", "9999"),
        },
    )

    rows = pick(desk, exchange)

    assert [r["symbol"] for r in rows] == [
        "B:GOLD", "A:GOLD"
    ]

    assert all(
        r.get("open_interest_usd") is None
        for r in rows
    )

    assert len(desk.requests) == 2


def test_raydium_base_oi_conversion():
    desk = Desk(
        [market("A:GOLD"), market("B:GOLD")],
        {
            "A:GOLD": ticker("A:GOLD", "5", "900"),
            "B:GOLD": ticker("B:GOLD", "10", "100"),
        },
    )

    rows = pick(desk, "raydium")

    assert rows[0]["symbol"] == "B:GOLD"
    assert float(rows[0]["open_interest_usd"]) == 1000


def test_sort_before_five_result_limit():
    rows = [market(f"D{i}:GOLD") for i in range(9)]

    tickers = {
        f"D{i}:GOLD": ticker(
            f"D{i}:GOLD",
            str(i + 1),
            str(i * 100),
        )
        for i in range(9)
    }

    desk = Desk(rows, tickers)

    result = pick(desk, "raydium")

    assert [r["symbol"] for r in result] == [
        "D8:GOLD", "D7:GOLD", "D6:GOLD",
        "D5:GOLD", "D4:GOLD",
    ]

    assert len(desk.requests[1]["symbols"]) == 9


def test_stale_zero_does_not_hide_market():
    desk = Desk(
        [market("A:GOLD")],
        {"A:GOLD": ticker("A:GOLD", "0", "0")},
        stale=("A:GOLD",),
    )

    assert len(pick(desk, "raydium")) == 1


def test_mismatched_ticker_identity():
    desk = Desk(
        [market("A:GOLD")],
        {
            "A:GOLD": ticker(
                "WRONG:GOLD", "0", "0"
            )
        },
    )

    rows = pick(desk, "raydium")

    assert len(rows) == 1
    assert rows[0].get("open_interest") is None


@pytest.mark.parametrize("exchange", [
    "binance",
    "hibachi",
    "mexc",
    "mt5",
    "phemex",
    "vestmarkets",
    "weex",
])
def test_excluded_exchange_has_no_bulk_request(exchange):
    desk = Desk(
        [market("A:GOLD")],
        {},
    )

    pick(desk, exchange)

    assert len(desk.requests) == 1


def test_hyperliquid_does_not_need_bulk_request():
    row = market("xyz:GOLD")
    row["open_interest_usd"] = "1000"

    desk = Desk([row], {})

    assert len(pick(desk, "hyperliquid")) == 1

    assert len(desk.requests) == 1


def test_chain_forwarded_to_bulk_request():
    desk = Desk(
        [market("A:GOLD")],
        {"A:GOLD": ticker("A:GOLD", "1", "100")},
    )

    pick(desk, "raydium", chain="test-chain")

    assert desk.requests[1]["chain"] == "test-chain"
