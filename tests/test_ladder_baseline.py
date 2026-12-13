"""Regression tests for existing ladder mathematics."""

from decimal import Decimal as D

import pytest

from plugins.trade.ladder_math import (
    ladder_distribution_weights,
    allocate_ladder_sizes,
    build_ladder_prices_linear,
    build_ladder_children,
    ladder_vwap,
)

from plugins.trade.ladder_math import (
    compute_ladder_with_min_notional,
    _ladder_distribution_weights as spot_weights,
)


@pytest.mark.parametrize("count", [1, 2, 10, 30, 100, 250])
@pytest.mark.parametrize("distribution", ["uniform", "half_gaussian"])
def test_distribution_parity(count, distribution):
    futures = ladder_distribution_weights(count, distribution)
    spot = spot_weights(count, distribution)

    assert len(futures) == count
    assert futures == spot
    assert all(w > 0 for w in futures)


def test_uniform_weights():
    assert ladder_distribution_weights(10, "uniform") == [D("1")] * 10


def test_half_gaussian_shape():
    weights = ladder_distribution_weights(100, "half_gaussian")

    assert weights[-1] == D("1")
    assert D("0.011") < weights[0] < D("0.012")
    assert all(a <= b for a, b in zip(weights, weights[1:]))


@pytest.mark.parametrize("distribution", ["uniform", "half_gaussian"])
@pytest.mark.parametrize("count", [10, 30, 100, 250])
def test_futures_quantity_conservation(distribution, count):
    sizes, submitted = allocate_ladder_sizes(
        D("100"), count, D("0.001"), distribution
    )

    assert len(sizes) == count
    assert sum(sizes) == submitted == D("100")
    assert all(s >= 0 for s in sizes)
    assert all(s % D("0.001") == 0 for s in sizes)


@pytest.mark.parametrize("start,end", [
    ("60", "30"),
    ("30", "60"),
])
def test_linear_price_grid(start, end):
    prices = build_ladder_prices_linear(
        D(start), D(end), 31, D("0.01")
    )

    assert len(prices) == 31
    assert prices[0] == D(start)
    assert prices[-1] == D(end)
    assert len(set(prices)) == 31


def test_futures_single_price():
    assert build_ladder_prices_linear(
        D("60"), D("30"), 1, D("0.01")
    ) == [D("45")]


def test_vwap():
    children = [
        {"price": "60", "size": "1"},
        {"price": "30", "size": "3"},
    ]

    assert ladder_vwap(children) == D("37.5")


@pytest.mark.parametrize("side,start,end", [
    ("buy", "60", "30"),
    ("sell", "30", "60"),
])
@pytest.mark.parametrize("distribution", ["uniform", "half_gaussian"])
def test_futures_children(side, start, end, distribution):
    children, total, vwap = build_ladder_children(
        side=side,
        distribution=distribution,
        order_count=30,
        total_volume=D("100"),
        start_price=D(start),
        end_price=D(end),
        size_increment=D("0.001"),
        price_increment=D("0.01"),
    )

    assert len(children) == 30
    assert sum(D(c["size"]) for c in children) == total
    assert total == D("100")
    assert D("30") <= vwap <= D("60")


INSTRUMENT = {
    "symbol": "SOLUSDC",
    "base": "SOL",
    "quote": "USDC",
    "size_step": "0.001",
    "price_tick": "0.01",
    "min_qty": "0.001",
    "min_notional": "1",
}


@pytest.mark.parametrize("distribution", ["uniform", "half_gaussian"])
def test_spot_base_quantity(distribution):
    plan = compute_ladder_with_min_notional(
        side="BUY",
        distribution=distribution,
        start_price=D("60"),
        end_price=D("30"),
        order_count=30,
        total_volume=D("1000"),
        instrument=INSTRUMENT,
        min_notional=D("1"),
    )

    assert len(plan.children) == 30
    assert sum(c.size for c in plan.children) == plan.total_size
    assert plan.total_size <= D("1000")
    assert all(c.notional >= D("1") for c in plan.children)
    assert plan.total_notional == sum(c.notional for c in plan.children)
    assert plan.vwap == plan.total_notional / plan.total_size


@pytest.mark.parametrize("distribution", ["uniform", "half_gaussian"])
def test_spot_quote_budget(distribution):
    plan = compute_ladder_with_min_notional(
        side="BUY",
        distribution=distribution,
        start_price=D("60"),
        end_price=D("30"),
        order_count=30,
        total_quote_budget=D("10000"),
        instrument=INSTRUMENT,
        min_notional=D("1"),
    )

    assert len(plan.children) == 30
    assert plan.total_notional <= D("10000")
    assert all(c.notional >= D("1") for c in plan.children)
    assert sum(c.size for c in plan.children) == plan.total_size
    assert plan.total_notional == sum(c.notional for c in plan.children)


def test_invalid_distribution():
    with pytest.raises(ValueError):
        ladder_distribution_weights(10, "invalid")


def test_insufficient_quantity():
    with pytest.raises(ValueError):
        allocate_ladder_sizes(
            D("0.01"), 100, D("0.001"), "uniform"
        )
