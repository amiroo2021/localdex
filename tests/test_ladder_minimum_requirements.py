from decimal import Decimal as D

import pytest

from plugins.trade.ladder_math import (
    minimum_ladder_requirements,
    allocate_constrained_ladder_sizes,
    allocate_constrained_quote_sizes,
    ladder_shape_valid,
)


@pytest.mark.parametrize(
    "distribution,expected",
    [
        ("uniform", ["4", "3", "3"]),
        ("half_gaussian", ["4", "4", "4"]),
        ("gaussian", ["4", "4", "3"]),
    ],
)
def test_shape_adjusted_minimum(distribution, expected):
    result = minimum_ladder_requirements(
        prices=[D("25"), D("50"), D("100")],
        size_increment=D("1"),
        distribution=distribution,
        min_notional=D("100"),
    )

    quantities = result["minimum_child_quantities"]

    assert quantities == [D(x) for x in expected]
    assert result["minimum_volume"] == sum(quantities)

    assert ladder_shape_valid(
        [int(x) for x in quantities],
        distribution,
    )


def test_fractional_quantity_increment():
    result = minimum_ladder_requirements(
        prices=[D("666"), D("1000")],
        size_increment=D("0.001"),
        distribution="half_gaussian",
        min_notional=D("100"),
    )

    assert result["minimum_child_quantities"] == [
        D("0.151"),
        D("0.151"),
    ]

    assert result["minimum_volume"] == D("0.302")


def test_minimum_quantity_dominates():
    result = minimum_ladder_requirements(
        prices=[D("100"), D("200")],
        size_increment=D("0.01"),
        distribution="uniform",
        min_qty=D("0.5"),
        min_notional=D("10"),
    )

    assert result["minimum_volume"] == D("1.00")


def test_incompatible_maximum():
    with pytest.raises(
        ValueError,
        match="INCOMPATIBLE_QUANTITY_CONSTRAINTS",
    ):
        minimum_ladder_requirements(
            prices=[D("25"), D("50")],
            size_increment=D("1"),
            distribution="uniform",
            max_qty=D("3"),
            min_notional=D("100"),
        )


def test_base_volume_diagnostic():
    with pytest.raises(
        ValueError,
        match=(
            "INSUFFICIENT_LADDER_VOLUME: "
            "Requested=10; "
            "Minimum required=12; "
            "Additional required=2"
        ),
    ):
        allocate_constrained_ladder_sizes(
            prices=[D("25"), D("50"), D("100")],
            total_volume=D("10"),
            size_increment=D("1"),
            distribution="half_gaussian",
            min_notional=D("100"),
        )


def test_quote_budget_diagnostic():
    with pytest.raises(
        ValueError,
        match=(
            "INSUFFICIENT_LADDER_QUOTE_BUDGET: "
            "Requested=600; "
            "Minimum required=700; "
            "Additional required=100"
        ),
    ):
        allocate_constrained_quote_sizes(
            prices=[D("25"), D("50"), D("100")],
            total_quote_budget=D("600"),
            size_increment=D("1"),
            distribution="half_gaussian",
            min_notional=D("100"),
        )


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_reported_minimum_is_allocatable(distribution):
    prices = [D("25"), D("50"), D("100")]

    result = minimum_ladder_requirements(
        prices=prices,
        size_increment=D("1"),
        distribution=distribution,
        min_notional=D("100"),
    )

    sizes = allocate_constrained_ladder_sizes(
        prices=prices,
        total_volume=result["minimum_volume"],
        size_increment=D("1"),
        distribution=distribution,
        min_notional=D("100"),
    )

    assert sum(sizes) == result["minimum_volume"]
