from copy import deepcopy
from decimal import Decimal

import pytest

from plugins.trade.ladder_math import (
    prepare_futures_ladder_plan,
    confirmed_futures_children,
)

EXCHANGES = [
    "nado",
    "bulk",
    "hyperliquid",
    "apex",
    "arcus",
]


@pytest.fixture(params=EXCHANGES)
def example(request):
    anatomy = {
        "operation": "ladder",
        "exchange": request.param,
        "account": "offline-test",
        "symbol": "ZEC",
        "side": "sell",
        "distribution": "half_gaussian",
        "order_count": 100,
        "total_volume": "100",
        "start_price": "600",
        "end_price": "1250",
    }

    instrument = {
        "symbol": "ZEC",
        "price_increment": "0.001",
        "size_increment": "0.00000001",
        "minimum_size": "0.00000001",
        "minimum_notional": "40",
        "maximum_size": "0",
        "price_rounding": "nearest",
        "allow_duplicate_prices": True,
    }

    plan = prepare_futures_ladder_plan(
        anatomy, instrument
    )

    return anatomy, instrument, plan


def test_exact_confirmed_children(example, monkeypatch):
    anatomy, instrument, plan = example

    import plugins.trade.ladder_math as engine

    def forbidden(*args, **kwargs):
        raise AssertionError(
            "Confirmed execution must not recalculate"
        )

    monkeypatch.setattr(
        engine, "compute_futures_ladder", forbidden
    )

    original = deepcopy(plan)

    prices, sizes = confirmed_futures_children(
        plan, anatomy, instrument
    )

    assert len(prices) == 100
    assert len(sizes) == 100

    assert list(zip(prices, sizes)) == [
        (
            Decimal(str(child["price"])),
            Decimal(str(child["size"])),
        )
        for child in original["children"]
    ]

    assert plan == original
    assert sum(sizes) == Decimal("100")


@pytest.mark.parametrize("field,value", [
    ("price_increment", "0.01"),
    ("size_increment", "0.001"),
    ("minimum_notional", "100"),
    ("symbol", "BTC"),
])
def test_changed_constraints_rejected(
    example, field, value
):
    anatomy, instrument, plan = example

    changed = dict(instrument, **{field: value})

    with pytest.raises(
        ValueError,
        match="CONFIRMED_LADDER_PLAN_CHANGED",
    ):
        confirmed_futures_children(
            plan, anatomy, changed
        )


@pytest.mark.parametrize("field,value", [
    ("account", "different-account"),
    ("exchange", "different-exchange"),
    ("symbol", "BTC"),
    ("total_volume", "200"),
    ("order_count", 99),
    ("side", "buy"),
    ("distribution", "uniform"),
])
def test_changed_request_rejected(
    example, field, value
):
    anatomy, instrument, plan = example

    changed = dict(anatomy, **{field: value})

    with pytest.raises(
        ValueError,
        match="CONFIRMED_LADDER_PLAN_CHANGED",
    ):
        confirmed_futures_children(
            plan, changed, instrument
        )


@pytest.mark.parametrize("field", ["price", "size"])
def test_changed_child_rejected(example, field):
    anatomy, instrument, plan = example

    changed = deepcopy(plan)
    changed["children"][50][field] = "999"

    with pytest.raises(
        ValueError,
        match="CONFIRMED_LADDER_PLAN_CHANGED",
    ):
        confirmed_futures_children(
            changed, anatomy, instrument
        )
