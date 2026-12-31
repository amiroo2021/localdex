from types import SimpleNamespace

import pytest

from plugins.trade.instrument_picker import (
    _enrich_price_liquidity,
    build_priced_candidates,
)


class Desk:
    def __init__(self, rows=(), snapshots=None):
        self.rows = list(rows)
        self.snapshots = snapshots or {}
        self.requests = []

    def capabilities(self, exchange):
        return ["list_instruments", "market_price"]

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

        elif request["operation"] == "market_price":
            result.market_price = self.snapshots.get(
                request["symbol"]
            )

        return result


@pytest.mark.parametrize(
    "exchange,quote",
    [
        ("arch", "aUSD"),
        ("aster", "USDT"),
        ("blinktest", "USDC"),
        ("imperial", "USD"),
        ("popdex", "USDT"),
    ],
)
def test_verified_quote_volume(exchange, quote):
    rows = [{"symbol": "BTC"}]

    desk = Desk(snapshots={
        "BTC-PERP": {
            "native_symbol": "BTC-PERP",
            "market_type": "perp",
            "quote": quote,
            "mark_price": "100",
            "volume_24h_quote": "12345",
        },
    })

    _enrich_price_liquidity(
        desk, exchange, "account", rows,
        [{
            "symbol": "BTC",
            "native_symbol": "BTC-PERP",
        }],
    )

    assert rows[0]["volume_24h_usd"] == "12345"
    assert desk.requests[0]["symbol"] == "BTC-PERP"


def test_ambiguous_display_alias_not_enriched():
    rows = [{"symbol": "BTC"}]
    desk = Desk()

    _enrich_price_liquidity(
        desk, "aster", "account", rows,
        [
            {"symbol": "BTC", "native_symbol": "BTCUSDT"},
            {"symbol": "BTC", "native_symbol": "BTCUSDC"},
        ],
    )

    assert not desk.requests
    assert "volume_24h_usd" not in rows[0]


def test_wrong_native_identity_not_enriched():
    rows = [{"symbol": "BTCUSDC"}]

    desk = Desk(snapshots={
        "BTCUSDC": {
            "native_symbol": "BTCUSDT",
            "quote": "USDT",
            "volume_24h_quote": "999",
        },
    })

    _enrich_price_liquidity(
        desk, "aster", "account", rows, rows,
    )

    assert "volume_24h_usd" not in rows[0]


def test_aster_native_contract_ranking():
    rows = []
    snapshots = {}

    for symbol, quote, volume in (
        ("BTCUSDC", "USDC", "100"),
        ("BTCUSDT", "USDT", "500"),
        ("BTCUSD1", "USD1", "900"),
        ("BTCU", "U", "1000"),
    ):
        rows.append({
            "symbol": symbol,
            "native_symbol": symbol,
            "base": "BTC",
            "quote": quote,
            "market_type": "perp",
        })

        snapshots[symbol] = {
            "symbol": "BTC",
            "native_symbol": symbol,
            "market_type": "perp",
            "quote": quote,
            "price": "100",
            "volume_24h_quote": volume,
        }

    desk = Desk(rows, snapshots)

    result = build_priced_candidates(
        desk, "aster", "account", "BTC",
        primary_native="BTCUSDT",
        limit=10,
    )

    symbols = [row["symbol"] for row in result]

    assert symbols[:2] == ["BTCUSDT", "BTCUSDC"]
    assert set(symbols) == set(snapshots)

    for row in result:
        if row["symbol"] in {"BTCUSD1", "BTCU"}:
            assert row.get("volume_24h_usd") is None


def test_exact_native_selection():
    desk = Desk(
        rows=[{
            "symbol": "BTCUSDC",
            "native_symbol": "BTCUSDC",
            "base": "BTC",
            "quote": "USDC",
            "market_type": "perp",
        }],
        snapshots={
            "BTCUSDC": {
                "native_symbol": "BTCUSDC",
                "quote": "USDC",
                "price": "100",
                "volume_24h_quote": "500",
            },
        },
    )

    result = build_priced_candidates(
        desk, "aster", "account", "BTCUSDC",
        primary_native="BTCUSDC",
    )

    assert [row["symbol"] for row in result] == ["BTCUSDC"]
