from decimal import Decimal as D
from confirmed_ladder_helper import central_test_children

import pytest

from plugins.trade.agents import x_arcus_agent as agent
from plugins.trade.ladder_math import (
    build_ladder_prices,
    allocate_constrained_ladder_sizes,
)

TIERS = (
    ("500", "0.001"),
    ("1000", "0.002"),
    ("2000", "0.005"),
    ("5000", "0.01"),
    ("10000", "0.02"),
    (None, "0.05"),
)

BASE = D("0.001")
STEP = D("0.000001")
MIN_QTY = D("0.01")
MAX_QTY = D("1000000")
MIN_NOTIONAL = D("5")


def build(
    distribution="half_gaussian",
    side="buy",
    count=100,
    volume="1000",
    low="499.990",
    high="500.020",
    min_qty=MIN_QTY,
    max_qty=MAX_QTY,
    min_notional=MIN_NOTIONAL,
):
    start, end = (
        (D(high), D(low))
        if side == "buy"
        else (D(low), D(high))
    )

    prices, sizes, allocated = central_test_children(
        "arcus", "SOL-USD", side, distribution,
        count, volume, start, end,
        {
            "price_increment": str(BASE),
            "size_increment": str(STEP),
            "minimum_size": str(min_qty),
            "maximum_size": str(max_qty),
            "minimum_notional": str(min_notional),
            "price_tick_tiers": TIERS,
            "price_rounding": "nearest",
            "allow_duplicate_prices": True,
        },
    )
    children = [
        {"price": price, "size": size}
        for price, size in zip(prices, sizes)
    ]
    return children, allocated, 0, len(children)


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("count", [10, 100, 500])
@pytest.mark.parametrize("low,high", [
    ("30", "60"),
    ("499.990", "500.020"),
    ("9999.980", "10000.100"),
])
def test_arcus_shared_ladder(
    distribution, side, count, low, high
):
    children, volume, omitted, kept = build(
        distribution=distribution,
        side=side,
        count=count,
        low=low,
        high=high,
    )

    assert len(children) == count
    assert kept == count
    assert omitted == 0

    prices = [c["price"] for c in children]
    sizes = [c["size"] for c in children]


    assert prices == sorted(
        prices, reverse=side == "buy"
    )

    assert sum(sizes) == volume
    assert D("999") <= volume <= D("1000")

    start, end = (
        (D(high), D(low))
        if side == "buy"
        else (D(low), D(high))
    )

    expected_prices = build_ladder_prices(
        start,
        end,
        count,
        BASE,
        price_tick_tiers=TIERS,
    )

    expected_sizes = allocate_constrained_ladder_sizes(
        expected_prices,
        D("1000"),
        STEP,
        distribution,
        min_qty=MIN_QTY,
        max_qty=MAX_QTY,
        min_notional=MIN_NOTIONAL,
    )

    assert prices == expected_prices
    assert sizes == expected_sizes

    for price, size in zip(prices, sizes):
        tick = D(next(
            tick for upper, tick in TIERS
            if upper is None or price < D(upper)
        ))

        assert D(low) <= price <= D(high)
        assert price % BASE == 0
        assert price % tick == 0
        assert size % STEP == 0
        assert MIN_QTY <= size <= MAX_QTY
        assert price * size >= MIN_NOTIONAL

    if distribution == "half_gaussian":
        assert sizes == sorted(sizes)

    elif distribution == "uniform":
        assert max(sizes) - min(sizes) <= STEP

    elif distribution == "gaussian":
        assert sizes[0] <= sizes[count // 2]
        assert sizes[-1] <= sizes[count // 2]

    if count == 500 and D(low) > 400:
        assert len(set(prices)) < count


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_minimum_quantity_redistribution(side):
    children, volume, omitted, kept = build(
        side=side,
        count=100,
        volume="2",
    )

    sizes = [c["size"] for c in children]

    assert kept == 100
    assert omitted == 0
    assert min(sizes) >= MIN_QTY
    assert sizes == sorted(sizes)
    assert D("1.998") <= volume <= D("2")


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_maximum_quantity_redistribution(side):
    children, volume, omitted, kept = build(
        side=side,
        count=100,
        volume="100",
        max_qty=D("2"),
    )

    sizes = [c["size"] for c in children]

    assert kept == 100
    assert omitted == 0
    assert max(sizes) <= D("2")
    assert sizes == sorted(sizes)
    assert D("99.9") <= volume <= D("100")


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
def test_impossible_minimum(distribution):
    with pytest.raises(ValueError):
        build(
            distribution=distribution,
            count=100,
            volume="0.1",
        )


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
def test_impossible_maximum(distribution):
    with pytest.raises(ValueError):
        build(
            distribution=distribution,
            count=100,
            volume="1000",
            max_qty=D("1"),
        )


def test_batch_size():
    assert agent._ARCUS_BATCH_SIZE == 100


def test_documented_minimum_fallback():
    assert agent._ARCUS_MIN_NOTIONAL_USD == D("5")
