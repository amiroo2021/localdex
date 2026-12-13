"""Tests for shared exchange quantity constraints."""

from decimal import Decimal as D

import pytest

from plugins.trade.ladder_math import ladder_quantity_bounds


def test_minimum_notional_bounds():
    lower, upper = ladder_quantity_bounds(
        prices=[D("60"), D("50"), D("40"), D("30")],
        size_increment=D("0.01"),
        min_notional=D("10"),
    )

    assert lower == [17, 20, 25, 34]
    assert upper == [None] * 4


def test_sell_direction_bounds():
    lower, upper = ladder_quantity_bounds(
        prices=[D("30"), D("40"), D("50"), D("60")],
        size_increment=D("0.01"),
        min_notional=D("10"),
    )

    assert lower == [34, 25, 20, 17]


def test_minimum_quantity_takes_precedence():
    lower, upper = ladder_quantity_bounds(
        prices=[D("60"), D("30")],
        size_increment=D("0.01"),
        min_qty=D("0.50"),
        min_notional=D("10"),
    )

    assert lower == [50, 50]


def test_minimum_quantity_rounds_up():
    lower, upper = ladder_quantity_bounds(
        prices=[D("60")],
        size_increment=D("0.01"),
        min_qty=D("0.105"),
    )

    assert lower == [11]


def test_maximum_quantity_rounds_down():
    lower, upper = ladder_quantity_bounds(
        prices=[D("60"), D("30")],
        size_increment=D("0.01"),
        max_qty=D("1.009"),
    )

    assert upper == [100, 100]


def test_no_exchange_minimum():
    lower, upper = ladder_quantity_bounds(
        prices=[D("60"), D("30")],
        size_increment=D("0.001"),
    )

    assert lower == [1, 1]
    assert upper == [None, None]


def test_incompatible_constraints():
    with pytest.raises(
        ValueError,
        match="INCOMPATIBLE_QUANTITY_CONSTRAINTS",
    ):
        ladder_quantity_bounds(
            prices=[D("30")],
            size_increment=D("0.01"),
            max_qty=D("0.20"),
            min_notional=D("10"),
        )


@pytest.mark.parametrize("price", ["0", "-1", "NaN", "Infinity"])
def test_invalid_price(price):
    with pytest.raises(ValueError, match="INVALID_CHILD_PRICE"):
        ladder_quantity_bounds(
            prices=[D(price)],
            size_increment=D("0.01"),
        )


@pytest.mark.parametrize("increment", ["0", "-1", "NaN"])
def test_invalid_increment(increment):
    with pytest.raises(ValueError, match="INVALID_SIZE_INCREMENT"):
        ladder_quantity_bounds(
            prices=[D("60")],
            size_increment=D(increment),
        )


@pytest.mark.parametrize("constraint", [
    "min_qty", "max_qty", "min_notional"
])
def test_negative_constraint(constraint):
    with pytest.raises(
        ValueError,
        match="INVALID_QUANTITY_CONSTRAINT",
    ):
        ladder_quantity_bounds(
            prices=[D("60")],
            size_increment=D("0.01"),
            **{constraint: D("-1")},
        )


from plugins.trade.ladder_math import ladder_shape_valid


@pytest.mark.parametrize("distribution,units", [
    ("uniform", [10, 10, 10, 10]),
    ("uniform", [10, 11, 10, 11]),
    ("half_gaussian", [1, 2, 5, 10]),
    ("half_gaussian", [3, 3, 5, 10]),
    ("half_gaussian", [3, 3, 3, 3]),
    ("gaussian", [1, 3, 8, 3, 1]),
    ("gaussian", [1, 3, 8, 8, 3, 1]),
    ("gaussian", [1, 3, 8, 9, 4, 2]),
    ("gaussian", [3, 3, 8, 3, 3]),
    ("uniform", [1]),
    ("half_gaussian", [1]),
    ("gaussian", [1]),
])
def test_valid_distribution_shape(distribution, units):
    assert ladder_shape_valid(units, distribution)


@pytest.mark.parametrize("distribution,units", [
    ("uniform", [10, 12, 10]),
    ("half_gaussian", [10, 5, 2, 1]),
    ("half_gaussian", [1, 5, 4, 10]),
    ("gaussian", [1, 8, 3, 8, 1]),
    ("gaussian", [1, 3, 8, 6, 1]),
    ("gaussian", [1, 3, 8, 5, 3, 1]),
    ("uniform", [0, 0, 0]),
    ("half_gaussian", [0, 1, 2]),
    ("gaussian", []),
])
def test_invalid_distribution_shape(distribution, units):
    assert not ladder_shape_valid(units, distribution)


def test_unsupported_distribution():
    with pytest.raises(
        ValueError, match="UNSUPPORTED_DISTRIBUTION"
    ):
        ladder_shape_valid([1, 2, 3], "unknown")


from plugins.trade.ladder_math import (
    allocate_constrained_ladder_sizes,
    allocate_ladder_sizes,
)


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
def test_valid_original_allocation_unchanged(distribution):
    prices = [D("60"), D("50"), D("40"), D("30")]

    original, _ = allocate_ladder_sizes(
        D("1000"), 4, D("0.01"), distribution
    )

    result = allocate_constrained_ladder_sizes(
        prices, D("1000"), D("0.01"),
        distribution, min_notional=D("10"),
    )

    assert result == original


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
@pytest.mark.parametrize("prices", [
    ["60", "50", "40", "30"],
    ["30", "40", "50", "60"],
])
def test_constrained_allocation(distribution, prices):
    prices = list(map(D, prices))

    sizes = allocate_constrained_ladder_sizes(
        prices, D("2"), D("0.01"),
        distribution, min_notional=D("10"),
    )

    assert len(sizes) == 4
    assert sum(sizes) == D("2")

    assert all(
        price * size >= D("10")
        for price, size in zip(prices, sizes)
    )

    assert ladder_shape_valid(
        [int(size / D("0.01")) for size in sizes],
        distribution,
    )


def test_half_gaussian_sell_minimum():
    sizes = allocate_constrained_ladder_sizes(
        [D("30"), D("40"), D("50"), D("60")],
        D("1.36"), D("0.01"),
        "half_gaussian",
        min_notional=D("10"),
    )

    assert sizes == [D("0.34")] * 4


def test_insufficient_volume():
    with pytest.raises(
        ValueError, match="INSUFFICIENT_LADDER_VOLUME"
    ):
        allocate_constrained_ladder_sizes(
            [D("60"), D("50"), D("40"), D("30")],
            D("0.5"), D("0.01"),
            "half_gaussian",
            min_notional=D("10"),
        )


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
def test_maximum_quantity_redistribution(distribution):
    sizes = allocate_constrained_ladder_sizes(
        [D("60"), D("50"), D("40"), D("30")],
        D("3"), D("0.01"),
        distribution,
        max_qty=D("1"),
    )

    assert sum(sizes) == D("3")
    assert max(sizes) <= D("1")

    assert ladder_shape_valid(
        [int(size / D("0.01")) for size in sizes],
        distribution,
    )


def test_volume_rounds_down():
    sizes = allocate_constrained_ladder_sizes(
        [D("60"), D("50"), D("40"), D("30")],
        D("2.009"), D("0.01"),
        "half_gaussian",
        min_notional=D("10"),
    )

    assert sum(sizes) == D("2.00")


@pytest.mark.parametrize("minimum,expected", [
    ("1", 23),
    ("10", 221),
])
def test_repeating_decimal_minimum_notional(
    minimum, expected
):
    lower, _ = ladder_quantity_bounds(
        [D("45.45454545454545454545454545")],
        D("0.001"),
        min_notional=D(minimum),
    )

    assert lower == [expected]


@pytest.mark.parametrize("minimum,expected", [
    ("1", 20),
    ("10", 200),
])
def test_exact_minimum_notional_no_extra_increment(
    minimum, expected
):
    lower, _ = ladder_quantity_bounds(
        [D("50")],
        D("0.001"),
        min_notional=D(minimum),
    )

    assert lower == [expected]


@pytest.mark.parametrize("minimum,volume", [
    ("1", "3.400"),
    ("10", "33.400"),
])
def test_large_half_gaussian_precision(
    minimum, volume
):
    count = 100
    step = D("0.001")

    prices = [
        D("30") + D("30") * D(i) / D(count - 1)
        for i in range(count)
    ]

    prices.reverse()

    sizes = allocate_constrained_ladder_sizes(
        prices,
        D(volume),
        step,
        "half_gaussian",
        min_notional=D(minimum),
    )

    assert len(sizes) == count
    assert sum(sizes) == D(volume)

    assert all(
        price * size >= D(minimum)
        for price, size in zip(prices, sizes)
    )

    assert ladder_shape_valid(
        [int(size / step) for size in sizes],
        "half_gaussian",
    )


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
def test_acceptable_underallocation(distribution):
    sizes = allocate_constrained_ladder_sizes(
        [D("60"), D("50"), D("40"), D("30")],
        D("100"),
        D("0.001"),
        distribution,
        max_qty=D("24.975"),
    )

    assert sum(sizes) == D("99.9")
    assert max(sizes) <= D("24.975")
    assert len(sizes) == 4


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
def test_excessive_underallocation_rejected(distribution):
    with pytest.raises(
        ValueError,
        match="LADDER_MAXIMUM_VOLUME_EXCEEDED",
    ):
        allocate_constrained_ladder_sizes(
            [D("60"), D("50"), D("40"), D("30")],
            D("100"),
            D("0.001"),
            distribution,
            max_qty=D("24.974"),
        )


def test_exact_volume_preferred():
    sizes = allocate_constrained_ladder_sizes(
        [D("60"), D("50"), D("40"), D("30")],
        D("100"),
        D("0.001"),
        "half_gaussian",
    )

    assert sum(sizes) == D("100")


def test_unavoidable_precision_underallocation():
    sizes = allocate_constrained_ladder_sizes(
        [D("60"), D("50")],
        D("1.009"),
        D("0.01"),
        "uniform",
    )

    assert sum(sizes) == D("1.00")
    assert sizes == [D("0.50"), D("0.50")]
