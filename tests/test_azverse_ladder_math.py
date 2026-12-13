from decimal import Decimal as D

import pytest

from plugins.trade.agents import x_azverse_agent as az
from plugins.trade.ladder_math import (
    build_ladder_prices,
    allocate_constrained_ladder_sizes,
)

INSTRUMENT = {
    "price_increment": "0.01",
    "size_increment": "0.01",
    "minimum_size": "0.01",
    "minimum_notional": "2",
}

DISTRIBUTIONS = [
    "uniform",
    "half_gaussian",
    "gaussian",
]


def build(distribution, side, count, volume, low, high,
          instrument=None):
    start, end = (
        (high, low) if side == "buy" else (low, high)
    )

    return az._build_ladder_children(
        native="sol_usdt",
        side=side,
        distribution=distribution,
        order_count=count,
        total_volume=D(volume),
        start_price=D(start),
        end_price=D(end),
        instrument=(
            INSTRUMENT if instrument is None else instrument
        ),
    )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("count", [10, 100, 200])
@pytest.mark.parametrize("low,high", [
    ("30", "50"),
    ("49", "50"),
    ("49.90", "50"),
])
def test_azverse_ladder(distribution, side, count, low, high):
    volume = D("1000")

    children = build(
        distribution, side, count, str(volume), low, high
    )

    prices = [D(c["price"]) for c in children]
    sizes = [D(c["origQty"]) for c in children]

    assert len(children) == count
    assert sum(sizes) == volume

    assert prices == sorted(
        prices, reverse=(side == "buy")
    )

    for child, price, size in zip(children, prices, sizes):
        assert D(low) <= price <= D(high)
        assert price % D("0.01") == 0
        assert size % D("0.01") == 0
        assert size >= D("0.01")
        assert price * size >= D("2")

        assert child["symbol"] == "sol_usdt"
        assert child["orderType"] == "LIMIT"
        assert child["timeInForce"] == "GTC"
        assert child["orderSide"] == side.upper()
        assert child["positionSide"] == (
            "LONG" if side == "buy" else "SHORT"
        )

    if distribution == "uniform":
        assert max(sizes) - min(sizes) <= D("0.01")

    elif distribution == "half_gaussian":
        assert sizes == sorted(sizes)
        assert sizes[0] == min(sizes)
        assert sizes[-1] == max(sizes)

    elif distribution == "gaussian":
        mid = count // 2

        assert sizes[:mid] == sorted(sizes[:mid])
        assert sizes[mid:] == sorted(
            sizes[mid:], reverse=True
        )

        for a, b in zip(sizes, reversed(sizes)):
            assert abs(a - b) <= D("0.01")

    start, end = (
        (high, low) if side == "buy" else (low, high)
    )

    expected_prices = build_ladder_prices(
        D(start), D(end), count, D("0.01"),
        allow_duplicate_prices=True,
        rounding="nearest",
        single_order="midpoint",
    )

    expected_sizes = allocate_constrained_ladder_sizes(
        prices=expected_prices,
        total_volume=volume,
        size_increment=D("0.01"),
        distribution=distribution,
        min_qty=D("0.01"),
        min_notional=D("2"),
    )

    assert prices == expected_prices
    assert sizes == expected_sizes

    if low == "49.90" and count >= 100:
        assert len(set(prices)) == 11
        assert len(set(prices)) < count


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_minimum_notional_redistribution(distribution, side):
    children = build(
        distribution, side, 20, "5", "30", "50"
    )

    sizes = [D(c["origQty"]) for c in children]

    assert len(children) == 20
    assert D("4.995") <= sum(sizes) <= D("5")

    for child in children:
        assert D(child["origQty"]) * D(child["price"]) >= D("2")

    if distribution == "half_gaussian":
        assert sizes == sorted(sizes)


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_impossible_ladder_rejected(distribution):
    with pytest.raises(ValueError):
        build(distribution, "buy", 100, "0.1", "30", "50")


@pytest.mark.parametrize("field", [
    "price_increment",
    "size_increment",
])
def test_missing_precision_rejected(field):
    instrument = dict(INSTRUMENT)
    instrument.pop(field)

    with pytest.raises(ValueError):
        build(
            "uniform", "buy", 10, "100",
            "30", "50", instrument
        )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_fractional_residual(distribution):
    children = build(
        distribution, "buy", 20, "100.007", "30", "50"
    )

    sizes = [D(c["origQty"]) for c in children]

    assert sum(sizes) == D("100.00")
    assert all(s % D("0.01") == 0 for s in sizes)
