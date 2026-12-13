"""Standard distribution regression tests."""

from decimal import Decimal as D

import pytest

from plugins.trade.ladder_math import (
    ladder_distribution_weights,
    allocate_ladder_sizes,
    build_ladder_children,
)


@pytest.mark.parametrize("count", [1, 2, 3, 10, 30, 100, 250])
@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
def test_valid_weights(count, distribution):
    weights = ladder_distribution_weights(count, distribution)

    assert len(weights) == count
    assert all(w > 0 for w in weights)


@pytest.mark.parametrize("count", [2, 3, 10, 30, 100, 250])
def test_half_gaussian_direction(count):
    weights = ladder_distribution_weights(count, "half_gaussian")

    assert weights[0] == min(weights)
    assert weights[-1] == max(weights)
    assert weights[-1] == D("1")
    assert all(a <= b for a, b in zip(weights, weights[1:]))


@pytest.mark.parametrize("count", [2, 3, 10, 11, 30, 31, 100, 250])
def test_full_gaussian_symmetry(count):
    weights = ladder_distribution_weights(count, "gaussian")

    assert weights == weights[::-1]
    assert weights[0] == weights[-1] == min(weights)

    middle = count // 2
    assert weights[middle] == max(weights)

    if count % 2:
        assert weights[middle] == D("1")

    assert all(
        a <= b
        for a, b in zip(weights[:middle], weights[1:middle+1])
    )


@pytest.mark.parametrize("count", [10, 30, 100, 250])
@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
def test_quantity_conservation(count, distribution):
    sizes, submitted = allocate_ladder_sizes(
        D("1000"), count, D("0.001"), distribution
    )

    assert len(sizes) == count
    assert sum(sizes) == submitted == D("1000")
    assert all(s > 0 for s in sizes)


@pytest.mark.parametrize("side,start,end", [
    ("buy", "60", "30"),
    ("sell", "30", "60"),
])
@pytest.mark.parametrize("count", [10, 30, 100, 250])
def test_half_gaussian_final_child_direction(side, start, end, count):
    children, total, vwap = build_ladder_children(
        side=side,
        distribution="half_gaussian",
        order_count=count,
        total_volume=D("1000"),
        start_price=D(start),
        end_price=D(end),
        size_increment=D("0.001"),
        price_increment=D("0.01"),
    )

    prices = [D(c["price"]) for c in children]
    sizes = [D(c["size"]) for c in children]

    assert len(children) == count
    assert prices[0] == D(start)
    assert prices[-1] == D(end)

    assert sizes[0] == min(sizes)
    assert sizes[-1] == max(sizes)
    assert all(a <= b for a, b in zip(sizes, sizes[1:]))

    assert sum(sizes) == total == D("1000")


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
@pytest.mark.parametrize("requested,increment,expected", [
    ("1.005", "0.01", "1.00"),
    ("1.009", "0.01", "1.00"),
    ("100.0009", "0.001", "100.000"),
    ("1000.009", "0.01", "1000.00"),
    ("1000", "0.001", "1000"),
])
def test_never_exceed_requested_quantity(
    distribution, requested, increment, expected
):
    sizes, submitted = allocate_ladder_sizes(
        D(requested), 10, D(increment), distribution
    )

    assert submitted == D(expected)
    assert submitted <= D(requested)
    assert sum(sizes) == submitted
    assert all(s % D(increment) == 0 for s in sizes)


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
@pytest.mark.parametrize("volume,count,increment", [
    ("1", 100, "0.01"),
    ("10", 100, "0.01"),
    ("1.005", 10, "0.01"),
    ("1.009", 10, "0.01"),
    ("100", 250, "0.001"),
    ("1000", 250, "0.001"),
])
def test_no_zero_volume_children(
    distribution, volume, count, increment
):
    sizes, submitted = allocate_ladder_sizes(
        D(volume), count, D(increment), distribution
    )

    assert len(sizes) == count
    assert all(s >= D(increment) for s in sizes)
    assert all(s % D(increment) == 0 for s in sizes)
    assert sum(sizes) == submitted
    assert submitted <= D(volume)

    if distribution == "half_gaussian":
        assert sizes[0] == min(sizes)
        assert sizes[-1] == max(sizes)
        assert all(
            a <= b for a, b in zip(sizes, sizes[1:])
        )

    elif distribution == "uniform":
        assert max(sizes) - min(sizes) <= D(increment)

    elif distribution == "gaussian":
        assert all(
            abs(a - b) <= D(increment)
            for a, b in zip(sizes, reversed(sizes))
        )
        assert sizes[count // 2] >= max(sizes) - D(increment)


@pytest.mark.parametrize("side,start,end", [
    ("buy", "60", "30"),
    ("sell", "30", "60"),
])
@pytest.mark.parametrize("volume", ["1", "10", "100", "1000"])
def test_half_gaussian_preserves_endpoints(
    side, start, end, volume
):
    children, total, vwap = build_ladder_children(
        side=side,
        distribution="half_gaussian",
        order_count=100,
        total_volume=D(volume),
        start_price=D(start),
        end_price=D(end),
        size_increment=D("0.01"),
        price_increment=D("0.01"),
    )

    sizes = [D(c["size"]) for c in children]

    assert len(children) == 100
    assert D(children[0]["price"]) == D(start)
    assert D(children[-1]["price"]) == D(end)
    assert all(s > 0 for s in sizes)
    assert sum(sizes) == total == D(volume)

    assert sizes[0] == min(sizes)
    assert sizes[-1] == max(sizes)
    assert all(
        a <= b for a, b in zip(sizes, sizes[1:])
    )


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
def test_reject_impossible_order_count(distribution):
    with pytest.raises(
        ValueError,
        match="INSUFFICIENT_VOLUME_FOR_ORDER_COUNT",
    ):
        allocate_ladder_sizes(
            D("0.99"), 100, D("0.01"), distribution
        )
