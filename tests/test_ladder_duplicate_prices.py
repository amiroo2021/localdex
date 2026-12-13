from decimal import Decimal as D

import pytest

from plugins.trade.ladder_math import (
    compute_ladder_with_min_notional,
    build_ladder_children,
    ladder_shape_valid,
)

INSTRUMENT = {
    "symbol": "SOLUSDC",
    "base": "SOL",
    "quote": "USDC",
    "size_step": "0.001",
    "price_tick": "0.01",
    "min_qty": "0.001",
    "min_notional": "10",
}

DISTRIBUTIONS = [
    "uniform",
    "half_gaussian",
    "gaussian",
]


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side,start,end", [
    ("BUY", "50", "49"),
    ("SELL", "49", "50"),
])
def test_spot_coin_duplicates(
    distribution, side, start, end
):
    plan = compute_ladder_with_min_notional(
        side=side,
        distribution=distribution,
        start_price=D(start),
        end_price=D(end),
        order_count=500,
        total_volume=D("1000"),
        instrument=INSTRUMENT,
        min_notional=D("10"),
    )

    prices = [c.price for c in plan.children]
    sizes = [c.size for c in plan.children]

    assert len(prices) == 500
    assert len(set(prices)) == 101
    assert prices == sorted(
        prices, reverse=side == "BUY"
    )

    assert all(
        c.price * c.size >= D("10")
        for c in plan.children
    )

    assert D("999") <= sum(sizes) <= D("1000")
    assert sum(sizes) == plan.total_size

    assert ladder_shape_valid(
        [int(s / D("0.001")) for s in sizes],
        distribution,
    )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_spot_quote_duplicates(distribution):
    plan = compute_ladder_with_min_notional(
        side="BUY",
        distribution=distribution,
        start_price=D("50"),
        end_price=D("49"),
        order_count=500,
        total_quote_budget=D("50000"),
        instrument=INSTRUMENT,
        min_notional=D("10"),
    )

    assert len(plan.children) == 500
    assert len({c.price for c in plan.children}) == 101

    actual = sum(
        c.price * c.size for c in plan.children
    )

    assert D("49950") <= actual <= D("50000")
    assert actual == plan.total_notional

    assert all(
        c.price * c.size >= D("10")
        for c in plan.children
    )

    assert ladder_shape_valid(
        [
            int(c.size / D("0.001"))
            for c in plan.children
        ],
        distribution,
    )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side,start,end", [
    ("buy", "50", "49"),
    ("sell", "49", "50"),
])
def test_futures_duplicates(
    distribution, side, start, end
):
    children, total, vwap = build_ladder_children(
        side=side,
        distribution=distribution,
        order_count=500,
        total_volume=D("1000"),
        start_price=D(start),
        end_price=D(end),
        size_increment=D("0.001"),
        price_increment=D("0.01"),
    )

    assert len(children) == 500

    prices = [D(c["price"]) for c in children]
    sizes = [D(c["size"]) for c in children]

    assert len(set(prices)) == 101
    assert sum(sizes) == total == D("1000")

    assert ladder_shape_valid(
        [int(s / D("0.001")) for s in sizes],
        distribution,
    )
