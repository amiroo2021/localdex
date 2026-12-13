from decimal import Decimal as D
from fractions import Fraction

import pytest

from plugins.trade.ladder_math import (
    allocate_constrained_quote_sizes,
    ladder_shape_valid,
)


@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
@pytest.mark.parametrize("count", [10, 30, 100])
@pytest.mark.parametrize("budget", ["1000", "10000"])
def test_quote_budget_allocation(
    distribution, count, budget
):
    step = D("0.001")
    budget = D(budget)

    prices = [
        D("60") - D("30") * D(i) / D(count - 1)
        for i in range(count)
    ]

    sizes = allocate_constrained_quote_sizes(
        prices,
        budget,
        step,
        distribution,
        min_notional=D("1"),
    )

    spent = sum(
        Fraction(p) * Fraction(s)
        for p, s in zip(prices, sizes)
    )

    assert len(sizes) == count
    assert spent <= Fraction(budget)

    assert Fraction(budget) - spent <= (
        Fraction(budget) / 1000
        + Fraction(max(prices)) * Fraction(step)
    )

    assert all(s > 0 for s in sizes)
    assert all(s % step == 0 for s in sizes)

    assert all(
        Fraction(p) * Fraction(s) >= 1
        for p, s in zip(prices, sizes)
    )

    assert ladder_shape_valid(
        [int(s / step) for s in sizes],
        distribution,
    )


@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
def test_insufficient_quote_budget(distribution):
    with pytest.raises(
        ValueError,
        match="INSUFFICIENT_LADDER_QUOTE_BUDGET",
    ):
        allocate_constrained_quote_sizes(
            [D("60"), D("50"), D("40"), D("30")],
            D("20"),
            D("0.001"),
            distribution,
            min_notional=D("10"),
        )


def test_quote_budget_maximum_quantity():
    sizes = allocate_constrained_quote_sizes(
        [D("60"), D("50"), D("40"), D("30")],
        D("180"),
        D("0.001"),
        "half_gaussian",
        max_qty=D("1"),
    )

    assert sizes == [D("1")] * 4


def test_quote_budget_excessive_underallocation():
    with pytest.raises(
        ValueError,
        match="LADDER_QUOTE_UNDERALLOCATION",
    ):
        allocate_constrained_quote_sizes(
            [D("60"), D("50"), D("40"), D("30")],
            D("1000"),
            D("0.001"),
            "uniform",
            max_qty=D("1"),
        )
