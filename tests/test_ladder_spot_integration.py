from decimal import Decimal as D

import pytest

from plugins.trade.ladder_math import (
    compute_ladder_with_min_notional,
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


@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_spot_coin_allocation(distribution, side):
    start, end = (
        (D("60"), D("30"))
        if side == "BUY"
        else (D("30"), D("60"))
    )

    plan = compute_ladder_with_min_notional(
        side=side,
        distribution=distribution,
        start_price=start,
        end_price=end,
        order_count=100,
        total_volume=D("100"),
        instrument=INSTRUMENT,
        min_notional=D("10"),
    )

    assert len(plan.children) == 100
    assert D("99.9") <= plan.total_size <= D("100")

    assert plan.total_size == sum(
        c.size for c in plan.children
    )

    assert all(
        c.notional >= D("10")
        for c in plan.children
    )

    assert ladder_shape_valid(
        [int(c.size / D("0.001")) for c in plan.children],
        distribution,
    )


@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
def test_spot_quote_allocation(distribution):
    plan = compute_ladder_with_min_notional(
        side="BUY",
        distribution=distribution,
        start_price=D("60"),
        end_price=D("30"),
        order_count=100,
        total_quote_budget=D("10000"),
        instrument=INSTRUMENT,
        min_notional=D("10"),
    )

    assert len(plan.children) == 100
    assert plan.total_notional <= D("10000")

    assert plan.total_notional == sum(
        c.notional for c in plan.children
    )

    assert plan.total_size == sum(
        c.size for c in plan.children
    )

    assert plan.vwap == (
        plan.total_notional / plan.total_size
    )

    assert all(
        c.notional >= D("10")
        for c in plan.children
    )

    assert ladder_shape_valid(
        [int(c.size / D("0.001")) for c in plan.children],
        distribution,
    )
