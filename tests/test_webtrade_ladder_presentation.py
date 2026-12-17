from copy import deepcopy
from unittest.mock import Mock

import webtrade as w

from plugins.trade.ladder_presentation import ladder_presentation
from decimal import Decimal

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


def test_authoritative_webtrade_confirmation(monkeypatch):
    plan, request = example()

    request.update({
        "operation": "ladder",
        "exchange": "nado",
        "symbol": plan["symbol"],
        "side": plan["side"],
        "distribution": plan["distribution"],
        "order_count": plan["order_count"],
        "total_volume": plan["requested_volume"],
    })

    summary = ladder_presentation(
        plan,
        request,
        {"base": "ZEC", "quote": "USD"},
    )

    preview = {
        "ladder_presentation": summary,
        "_agent_ladder_plan": plan,
        "maximum_orders": 200,
        "children": deepcopy(plan["children"]),
    }

    original = deepcopy(preview)

    monkeypatch.setattr(w, "page", lambda body: body)
    monkeypatch.setattr(w, "header", lambda session: "")
    monkeypatch.setattr(w, "ladder_preview_chart", lambda *a: "")
    monkeypatch.setattr(w, "discovery_link", lambda *a, **k: "")

    confirm = Mock(return_value="<form>Confirm</form>")
    monkeypatch.setattr(w, "ladder_confirmation_form", confirm)

    html = w.futures_ladder_review(
        None, request, preview, "test-confirmation"
    )

    assert "Confirm Ladder" in html
    assert "ZEC Half Gaussian" in html
    assert "40 USD" in html
    assert "0.00000001" in html
    assert "Centralized ladder validated" in html
    assert "Estimated preview only" not in html

    for number in (1, 2, 3, 50, 51, 52, 98, 99, 100):
        assert f"<td>{number}</td>" in html

    assert "<td>4</td>" not in html
    assert "<td>97</td>" not in html

    assert html.count('colspan="3"') == 2

    assert preview == original
    assert len(preview["children"]) == 100

    confirm.assert_called_once_with(
        None, request, preview, "test-confirmation"
    )
