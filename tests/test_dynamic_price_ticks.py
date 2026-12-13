from decimal import Decimal as D

import pytest

from plugins.trade.ladder_math import (
    build_ladder_prices,
    normalize_price_tick_tiers,
    price_tick_for_value,
)

BASE = D("0.001")

TIERS = normalize_price_tick_tiers([
    ("500", "0.001"),
    ("1000", "0.002"),
    ("2000", "0.005"),
    ("5000", "0.01"),
    ("10000", "0.02"),
    (None, "0.05"),
])


@pytest.mark.parametrize("boundary,tick", [
    ("500", "0.002"),
    ("1000", "0.005"),
    ("2000", "0.01"),
    ("5000", "0.02"),
    ("10000", "0.05"),
])
def test_exclusive_boundary(boundary, tick):
    assert price_tick_for_value(
        D(boundary), TIERS, BASE
    ) == D(tick)


@pytest.mark.parametrize("boundary", [
    "500", "1000", "2000", "5000", "10000"
])
@pytest.mark.parametrize("descending", [False, True])
@pytest.mark.parametrize("rounding", ["nearest", "down"])
@pytest.mark.parametrize("count", [10, 100, 500])
def test_against_brute_force(
    boundary, descending, rounding, count
):
    boundary = D(boundary)
    low = boundary - D("0.137")
    high = boundary + D("0.163")

    start, end = (
        (high, low) if descending else (low, high)
    )

    valid = []

    for unit in range(
        int(low / BASE),
        int(high / BASE) + 1
    ):
        price = D(unit) * BASE

        tick = next(
            tick for upper, tick in TIERS
            if upper is None or price < upper
        )

        if price % tick == 0:
            valid.append(price)

    expected = []

    for i in range(count):
        raw = (
            start + (end - start)
            * D(i) / D(count - 1)
        )

        if rounding == "nearest":
            selected = min(
                valid,
                key=lambda p: (abs(p - raw), -p)
            )
        else:
            below = [p for p in valid if p <= raw]
            selected = max(below) if below else min(valid)

        expected.append(selected)

    actual = build_ladder_prices(
        start,
        end,
        count,
        BASE,
        price_tick_tiers=TIERS,
        rounding=rounding,
    )

    assert actual == expected
    assert len(actual) == count


@pytest.mark.parametrize("tiers", [
    [(None, "0")],
    [(None, "-0.01")],
    [(None, "NaN")],
    [("500", "0.001")],
    [(None, "0.001"), (None, "0.002")],
    [("500", "0.001"), ("400", "0.002"),
     (None, "0.005")],
    [("500", "0.001"), ("500", "0.002"),
     (None, "0.005")],
])
def test_invalid_tiers(tiers):
    with pytest.raises(ValueError):
        normalize_price_tick_tiers(tiers)


def test_no_valid_price():
    with pytest.raises(
        ValueError,
        match="NO_VALID_PRICE_LEVEL_INSIDE_RANGE"
    ):
        build_ladder_prices(
            D("10000.011"),
            D("10000.019"),
            10,
            BASE,
            price_tick_tiers=TIERS,
        )


def test_duplicate_prices_preserved():
    prices = build_ladder_prices(
        D("10000"),
        D("10000.10"),
        500,
        BASE,
        price_tick_tiers=TIERS,
    )

    assert len(prices) == 500
    assert len(set(prices)) == 3


def test_duplicate_prices_optional_rejection():
    with pytest.raises(
        ValueError,
        match="DUPLICATE_LADDER_PRICES"
    ):
        build_ladder_prices(
            D("10000"),
            D("10000.10"),
            500,
            BASE,
            price_tick_tiers=TIERS,
            allow_duplicate_prices=False,
        )


def test_fixed_tick_compatibility():
    args = (D("60"), D("30"), 500, BASE)

    assert build_ladder_prices(*args) == (
        build_ladder_prices(*args, price_tick_tiers=[])
    )
