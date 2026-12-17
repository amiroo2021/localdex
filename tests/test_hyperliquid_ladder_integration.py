from decimal import Decimal as D
from confirmed_ladder_helper import hyperliquid_test_requests

import pytest

from plugins.trade.agents import x_hyperliquid_agent as hl
from plugins.trade.ladder_math import ladder_shape_valid


DISTRIBUTIONS = [
    "uniform",
    "half_gaussian",
    "gaussian",
]


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("symbol,start,end,volume,precision", [
    ("SOL", "60", "30", "1000", 3),
    ("BTC", "60000", "30000", "1", 5),
    ("HYPE", "70", "40", "1000", 2),
    ("SOL", "50", "49", "1000", 3),
])
def test_hyperliquid_ladder(
    distribution, side, symbol,
    start, end, volume, precision
):
    start, end = D(start), D(end)
    volume = D(volume)
    increment = D(10) ** (-precision)

    if side == "sell":
        start, end = end, start

    orders, submitted = hyperliquid_test_requests(
        symbol=symbol,
        side=side,
        distribution=distribution,
        order_count=100,
        total_volume=volume,
        start_price=start,
        end_price=end,
        sz_decimals=precision,
        size_increment=increment,
    )

    assert len(orders) == 100

    prices = [o["limit_px"] for o in orders]
    sizes = [o["sz"] for o in orders]

    assert prices == sorted(
        prices, reverse=side == "buy"
    )

    assert all(
        min(start, end) <= p <= max(start, end)
        for p in prices
    )

    assert all(
        hl._hyperliquid_price_is_valid(p, precision)
        for p in prices
    )

    assert all(s >= increment for s in sizes)
    assert all(s % increment == 0 for s in sizes)

    assert all(
        p * s >= D("10")
        for p, s in zip(prices, sizes)
    )

    assert sum(sizes) == submitted
    assert volume * D("0.999") <= submitted <= volume

    assert ladder_shape_valid(
        [int(s / increment) for s in sizes],
        distribution,
    )

    for order in orders:
        assert order["coin"] == symbol
        assert order["is_buy"] == (side == "buy")
        assert order["reduce_only"] is False
        assert order["order_type"] == {
            "limit": {"tif": "Gtc"}
        }


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_duplicate_prices_preserved(distribution, side):
    start, end = D("50"), D("49")

    if side == "sell":
        start, end = end, start

    orders, submitted = hyperliquid_test_requests(
        symbol="SOL",
        side=side,
        distribution=distribution,
        order_count=500,
        total_volume=D("1000"),
        start_price=start,
        end_price=end,
        sz_decimals=4,
        size_increment=D("0.0001"),
    )

    prices = [o["limit_px"] for o in orders]

    assert len(orders) == 500
    assert len(set(prices)) == 101
    assert len({id(o) for o in orders}) == 500

    assert sum(o["sz"] for o in orders) == submitted

    assert all(
        o["sz"] * o["limit_px"] >= D("10")
        for o in orders
    )

    assert ladder_shape_valid(
        [int(o["sz"] / D("0.0001")) for o in orders],
        distribution,
    )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_impossible_ladder_rejected(distribution):
    with pytest.raises(ValueError):
        hyperliquid_test_requests(
            symbol="SOL",
            side="buy",
            distribution=distribution,
            order_count=100,
            total_volume=D("1"),
            start_price=D("60"),
            end_price=D("30"),
            sz_decimals=3,
            size_increment=D("0.001"),
        )
