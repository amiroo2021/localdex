from types import SimpleNamespace

import pytest

from plugins.trade.instrument_picker import (
    build_priced_candidates,
    candidate_liquidity_label,
)


class Desk:
    def __init__(self, rows):
        self.rows = rows
        self.requests = []

    def capabilities(self, exchange):
        return ["list_instruments"]

    def execute(self, request):
        self.requests.append(request)

        assert request["operation"] == "list_instruments"

        return SimpleNamespace(
            success=True,
            operation=request["operation"],
            exchange=request["exchange"],
            account=request["account"],
            data={"instruments": self.rows},
        )


def market(symbol, oi=None, volume=None, kind="perp"):
    return {
        "instrument": symbol,
        "price": "100",
        "market_type": kind,
        "open_interest_usd": oi,
        "volume_24h_usd": volume,
    }


def pick(rows, query="GOLD", exchange="hyperliquid", **kwargs):
    return build_priced_candidates(
        Desk(rows),
        exchange,
        "test",
        query,
        **kwargs,
    )


def symbols(rows):
    return [row["symbol"] for row in rows]


@pytest.mark.parametrize("query", [
    "XAU", "GOLD", "XAUUSD", "xyz:GOLD"
])
def test_gold_aliases_and_zero_oi(query):

    rows = [
        market("flx:GOLD", "0", "0"),
        market("hyna:GOLD", "0", "0"),
        market("io:GOLD", "0", "0"),
        market("km:GOLD", "0", "0"),
        market("mkts:GOLD", "0", "0"),
        market("xyz:GOLD", "278000000", "42000000"),
    ]

    assert symbols(pick(rows, query)) == ["xyz:GOLD"]


def test_filter_and_sort_before_limit():
    rows = [
        market(f"d{i}:GOLD", str(i * 1000), "0")
        for i in range(10)
    ]

    assert symbols(pick(rows)) == [
        "d9:GOLD",
        "d8:GOLD",
        "d7:GOLD",
        "d6:GOLD",
        "d5:GOLD",
    ]


def test_volume_secondary_sort():
    rows = [
        market("a:GOLD", "1000", "500"),
        market("b:GOLD", "1000", "900"),
        market("c:GOLD", "2000", "10"),
    ]

    assert symbols(pick(rows)) == [
        "c:GOLD", "b:GOLD", "a:GOLD"
    ]


def test_primary_cannot_bypass_zero_oi_filter():
    rows = [
        market("flx:GOLD", "0", "0"),
        market("xyz:GOLD", "1000", "500"),
    ]

    result = pick(
        rows,
        primary_native="flx:GOLD",
        agent_candidates=["flx:GOLD"],
    )

    assert symbols(result) == ["xyz:GOLD"]


def test_exact_zero_oi_is_not_offered():
    rows = [
        market("flx:GOLD", "0", "0"),
        market("xyz:GOLD", "1000", "500"),
    ]

    assert pick(
        rows,
        query="flx:GOLD",
        primary_native="flx:GOLD",
    ) == []


def test_unknown_hyperliquid_oi_is_not_offered():
    assert pick([
        market("xyz:GOLD", None, "1000")
    ]) == []


def test_unrelated_high_liquidity_does_not_win():
    rows = [
        market("xyz:GOLD", "1000", "500"),
        market("xyz:BTC", "999999999", "999999999"),
        market("vntl:GOLDJM", "99999999", "99999999"),
    ]

    assert symbols(pick(rows)) == ["xyz:GOLD"]


def test_other_exchange_volume_fallback():
    rows = [
        market("a:GOLD", None, "100"),
        market("b:GOLD", None, "200"),
        market("c:GOLD", "0", "999"),
    ]

    assert symbols(
        pick(rows, exchange="example")
    ) == ["b:GOLD", "a:GOLD"]


def test_spot_uses_volume_not_oi():
    rows = [
        market("GOLDUSDT", "0", "100", "spot"),
        market("GOLDUSDC", None, "200", "spot"),
        market("GOLD-PERP", "999999", "999999", "perp"),
    ]

    assert symbols(
        pick(
            rows,
            exchange="example",
            market_type="spot",
        )
    ) == ["GOLDUSDC", "GOLDUSDT"]


def test_chain_forwarded():
    desk = Desk([
        market("xyz:GOLD", "1000", "2000")
    ])

    build_priced_candidates(
        desk, "hyperliquid", "test", "GOLD",
        chain="test-chain",
    )

    assert desk.requests[0]["chain"] == "test-chain"


def test_compact_liquidity_label():
    assert candidate_liquidity_label(
        market("xyz:GOLD", "278625261", "42000000")
    ) == "OI $278.63M"
