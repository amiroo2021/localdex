from decimal import Decimal as D

import pytest

from plugins.trade.ladder_math import (
    compute_futures_ladder,
    allocate_constrained_ladder_sizes,
    build_ladder_prices,
)


def instrument():
    return {
        "symbol": "ZEC-PERP",
        "price_increment": D("0.01"),
        "size_increment": D("0.001"),
        "minimum_size": D("0.001"),
        "minimum_notional": D("100"),
        "maximum_size": D("0"),
        "price_rounding": "nearest",
        "single_order": "start",
        "allow_duplicate_prices": True,
    }


def calculate(**overrides):
    args = {
        "side": "sell",
        "distribution": "half_gaussian",
        "start_price": D("666"),
        "end_price": D("1000"),
        "order_count": 50,
        "total_volume": D("20"),
        "instrument": instrument(),
    }

    args.update(overrides)

    return compute_futures_ladder(**args)


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_preserves_existing_math(distribution):
    plan = calculate(distribution=distribution)

    prices = build_ladder_prices(
        start_price=D("666"),
        end_price=D("1000"),
        order_count=50,
        price_increment=D("0.01"),
        rounding="nearest",
        single_order="start",
        allow_duplicate_prices=True,
    )

    sizes = allocate_constrained_ladder_sizes(
        prices=prices,
        total_volume=D("20"),
        size_increment=D("0.001"),
        distribution=distribution,
        min_qty=D("0.001"),
        min_notional=D("100"),
    )

    assert [c.price for c in plan.children] == prices
    assert [c.size for c in plan.children] == sizes
    assert len(plan.children) == 50
    assert plan.total_size <= D("20")

    for child in plan.children:
        assert child.notional >= D("100")
        assert child.price % D("0.01") == 0
        assert child.size % D("0.001") == 0


@pytest.mark.parametrize(
    "key",
    [
        "price_increment",
        "size_increment",
        "minimum_size",
        "minimum_notional",
        "maximum_size",
    ],
)
def test_missing_constraints_are_not_invented(key):
    meta = instrument()
    del meta[key]

    with pytest.raises(
        ValueError,
        match=f"MISSING_INSTRUMENT_CONSTRAINT:{key}",
    ):
        calculate(instrument=meta)


def test_explicit_zero_minimum_notional():
    meta = instrument()
    meta["minimum_notional"] = D("0")

    plan = calculate(instrument=meta)

    assert len(plan.children) == 50


def test_insufficient_volume_rejected():
    with pytest.raises(
        ValueError,
        match="INSUFFICIENT_LADDER_VOLUME",
    ):
        calculate(total_volume=D("6.25"))


def test_buy_direction():
    plan = calculate(
        side="buy",
        start_price=D("1000"),
        end_price=D("666"),
    )

    assert plan.children[0].price == D("1000")
    assert plan.children[-1].price == D("666")


def test_dynamic_price_tick_tiers():
    meta = instrument()

    meta.update({
        "price_increment": D("0"),
        "price_tick_tiers": [
            (D("800"), D("0.1")),
            (None, D("0.5")),
        ],
    })

    plan = calculate(instrument=meta)

    assert len(plan.children) == 50

    for child in plan.children:
        tick = (
            D("0.1")
            if child.price < D("800")
            else D("0.5")
        )

        assert child.price % tick == 0
        assert child.notional >= D("100")


def test_combined_fixed_and_dynamic_ticks():
    meta = instrument()

    meta.update({
        "price_increment": D("0.05"),
        "price_tick_tiers": [
            (D("800"), D("0.1")),
            (None, D("0.5")),
        ],
    })

    plan = calculate(instrument=meta)

    for child in plan.children:
        tick = (
            D("0.1")
            if child.price < D("800")
            else D("0.5")
        )

        assert child.price % D("0.05") == 0
        assert child.price % tick == 0


def test_significant_figure_pricing():
    meta = instrument()

    meta.update({
        "price_increment": D("0"),
        "max_significant_figures": 5,
        "max_decimal_places": 3,
        "allow_integer_prices": True,
    })

    plan = calculate(instrument=meta)

    assert len(plan.children) == 50

    for child in plan.children:
        price = child.price

        assert price % D("0.001") == 0

        if price != price.to_integral_value():
            assert len(
                price.normalize().as_tuple().digits
            ) <= 5


def test_decimal_precision_without_fixed_tick():
    meta = instrument()

    meta.update({
        "price_increment": D("0"),
        "max_decimal_places": 2,
    })

    plan = calculate(instrument=meta)

    assert all(
        c.price % D("0.01") == 0
        for c in plan.children
    )


def test_missing_all_price_constraints():
    meta = instrument()
    meta["price_increment"] = D("0")

    with pytest.raises(
        ValueError,
        match="MISSING_INSTRUMENT_PRICE_CONSTRAINT",
    ):
        calculate(instrument=meta)


@pytest.mark.parametrize(
    "key,value",
    [
        ("max_significant_figures", 0),
        ("max_significant_figures", "5"),
        ("max_decimal_places", -1),
        ("max_decimal_places", "3"),
    ],
)
def test_invalid_precision_metadata(key, value):
    meta = instrument()
    meta[key] = value

    with pytest.raises(ValueError):
        calculate(instrument=meta)


def test_duplicate_price_restriction():
    meta = instrument()

    meta.update({
        "price_increment": D("1"),
        "allow_duplicate_prices": False,
    })

    with pytest.raises(
        ValueError,
        match="DUPLICATE_LADDER_PRICES",
    ):
        calculate(
            instrument=meta,
            start_price=D("666"),
            end_price=D("670"),
            order_count=50,
        )
