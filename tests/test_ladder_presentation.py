from copy import deepcopy
from decimal import Decimal

import pytest

from plugins.trade.ladder_presentation import (
    exact_number,
    ladder_presentation,
    ladder_confirmation_text,
)


def example(count=100):
    children = [
        {
            "price": str(Decimal("600") + i),
            "size": "0.12345678",
        }
        for i in range(count)
    ]

    allocated = Decimal("0.12345678") * count

    plan = {
        "symbol": "ZEC-PERP",
        "side": "sell",
        "distribution": "half_gaussian",
        "order_count": count,
        "requested_volume": str(allocated),
        "allocated_volume": str(allocated),
        "unallocated_volume": "0",
        "children": children,
        "instrument": {
            "minimum_notional": "40",
            "size_increment": "0.00000001",
            "price_increment": "0.001",
        },
    }

    request = {
        "exchange": "bulk",
        "account": "bitget",
        "start_price": "600",
        "end_price": str(599 + count),
    }

    return plan, request


def test_exact_precision():
    assert exact_number("0.00000001") == "0.00000001"
    assert exact_number("1250.00100") == "1,250.00100"


def test_first_middle_last():
    plan, request = example()

    summary = ladder_presentation(
        plan, request,
        {"base": "ZEC", "quote": "USD"},
    )

    rows = [
        r for r in summary["rows"]
        if not r.get("gap")
    ]

    assert [r["order"] for r in rows] == [
        1, 2, 3, 50, 51, 52, 98, 99, 100
    ]

    assert sum(
        bool(r.get("gap"))
        for r in summary["rows"]
    ) == 2

    for row in rows:
        child = plan["children"][row["order"] - 1]
        assert row["price"] == exact_number(child["price"])
        assert row["size"] == exact_number(child["size"])


@pytest.mark.parametrize("count", range(1, 10))
def test_small_ladders_show_every_order(count):
    plan, request = example(count)
    summary = ladder_presentation(plan, request)

    assert [r["order"] for r in summary["rows"]] == list(
        range(1, count + 1)
    )


def test_presentation_does_not_modify_plan():
    plan, request = example()
    original = deepcopy(plan)

    summary = ladder_presentation(plan, request)
    ladder_confirmation_text(summary)

    assert plan == original


def test_units_and_direction():
    plan, request = example()

    summary = ladder_presentation(
        plan, request,
        {"base": "ZEC", "quote": "USD"},
        exchange_label="Bulk",
    )

    text = ladder_confirmation_text(summary)

    assert "Exchange/Account: Bulk / bitget" in text
    assert "🔴 ZEC Half Gaussian" in text
    assert "Minimum notional: 40 USD" in text
    assert "Size increment: 0.00000001" in text
    assert "Allocated volume: 12.34567800 ZEC" in text
    assert "✓ Centralized ladder validated" in text


def test_unallocated_volume_visible():
    plan, request = example()

    plan["requested_volume"] = "13"
    plan["unallocated_volume"] = "0.654322"

    summary = ladder_presentation(
        plan, request, {"base": "ZEC"}
    )

    assert (
        "Unallocated volume", "0.654322 ZEC"
    ) in summary["fields"]


def test_unknown_units_not_invented():
    plan, request = example()
    summary = ladder_presentation(plan, request)

    assert summary["volume_unit"] == ""
    assert summary["quote_unit"] == ""
    assert ("Minimum notional", "40") in summary["fields"]
