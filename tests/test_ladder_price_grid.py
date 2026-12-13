from decimal import Decimal as D

import pytest

from plugins.trade.ladder_math import build_ladder_prices


@pytest.mark.parametrize("count", [500, 1001, 2000])
@pytest.mark.parametrize("start,end", [
    ("50", "40"),
    ("40", "50"),
])
def test_fixed_tick_prices(count, start, end):
    prices = build_ladder_prices(
        D(start), D(end), count, D("0.01")
    )

    assert len(prices) == count
    assert prices[0] == D(start)
    assert prices[-1] == D(end)

    assert all(
        D("40") <= p <= D("50")
        for p in prices
    )

    assert all(
        p % D("0.01") == 0
        for p in prices
    )

    assert prices == sorted(
        prices,
        reverse=D(start) > D(end),
    )

    if count <= 1001:
        assert len(set(prices)) == count
    else:
        assert len(set(prices)) < count


def test_tight_range_duplicates():
    prices = build_ladder_prices(
        D("50"), D("49"), 500, D("0.01")
    )

    assert len(prices) == 500
    assert len(set(prices)) == 101


def test_duplicate_restriction():
    with pytest.raises(
        ValueError,
        match="DUPLICATE_LADDER_PRICES",
    ):
        build_ladder_prices(
            D("50"), D("49"), 500, D("0.01"),
            allow_duplicate_prices=False,
        )


@pytest.mark.parametrize("start,end", [
    ("58.96551", "40.12345"),
    ("60000", "30000"),
    ("0.000123456", "0.000098765"),
    ("9999.99", "10000.01"),
])
@pytest.mark.parametrize("max_decimals", [5, 7])
def test_significant_figure_prices(
    start, end, max_decimals
):
    prices = build_ladder_prices(
        D(start), D(end), 500,
        max_significant_figures=5,
        max_decimal_places=max_decimals,
    )

    assert len(prices) == 500

    for price in prices:
        assert min(D(start), D(end)) <= price
        assert price <= max(D(start), D(end))

        if price != price.to_integral_value():
            assert len(
                price.normalize().as_tuple().digits
            ) <= 5

            assert max(
                0,
                -price.normalize().as_tuple().exponent,
            ) <= max_decimals


@pytest.mark.parametrize("mode,expected", [
    ("start", "60"),
    ("midpoint", "45"),
])
def test_single_order(mode, expected):
    assert build_ladder_prices(
        D("60"), D("30"), 1, D("0.01"),
        single_order=mode,
    ) == [D(expected)]


@pytest.mark.parametrize("rounding,expected", [
    ("nearest", "50.02"),
    ("down", "50.01"),
])
def test_rounding_modes(rounding, expected):
    prices = build_ladder_prices(
        D("50.036"), D("50.001"), 3, D("0.01"),
        rounding=rounding,
    )

    assert prices[1] == D(expected)


def test_non_aligned_boundaries():
    prices = build_ladder_prices(
        D("50.005"), D("49.005"), 100, D("0.01")
    )

    assert max(prices) <= D("50.005")
    assert min(prices) >= D("49.005")


def test_no_valid_tick():
    with pytest.raises(
        ValueError,
        match="NO_VALID_PRICE_LEVEL_INSIDE_RANGE",
    ):
        build_ladder_prices(
            D("50.009"), D("50.001"), 10, D("0.01")
        )
