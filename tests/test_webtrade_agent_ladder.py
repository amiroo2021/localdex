from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import webtrade as w
from plugins.trade.tradedesk import (
    uses_agent_ladder_planning,
)


@pytest.fixture
def example():
    request = {
        "operation": "ladder",
        "exchange": "nado",
        "account": "test",
        "symbol": "ZEC-PERP",
        "side": "sell",
        "distribution": "uniform",
        "order_count": "2",
        "total_volume": "2",
        "start_price": "666",
        "end_price": "1000",
    }

    plan = {
        "symbol": "ZEC-PERP",
        "side": "sell",
        "distribution": "uniform",
        "order_count": 2,
        "requested_volume": "2",
        "allocated_volume": "2",
        "unallocated_volume": "0",
        "estimated_notional": "1666",
        "vwap": "833",
        "minimum_price": "666",
        "maximum_price": "1000",
        "children": [
            {"price": "666", "size": "1"},
            {"price": "1000", "size": "1"},
        ],
        "instrument": {
            "symbol": "ZEC-PERP",
            "product_id": 99,
            "minimum_size": "0.001",
            "size_increment": "0.001",
            "price_increment": "0.01",
            "minimum_notional": "100",
            "trading_status": "live",
        },
    }

    from plugins.trade.ladder_math import seal_confirmed_futures_plan

    plan = seal_confirmed_futures_plan(plan, request)

    desk = Mock()

    desk.plan_ladder.return_value = SimpleNamespace(
        success=True,
        data={"plan": plan},
    )

    return desk, request, plan


def test_shared_migration_policy():
    assert uses_agent_ladder_planning("nado")
    assert uses_agent_ladder_planning("NADO")
    assert uses_agent_ladder_planning("mt5")
    for exchange in (
        "bulk", "hyperliquid", "apex", "arcus"
    ):
        assert uses_agent_ladder_planning(exchange)
    # WebTrade delegates through a lazy-import wrapper.
    # Verify policy equivalence, not Python object identity.
    for exchange in (
        "nado", "NADO", "mt5", "bulk",
        "hyperliquid", "apex", "arcus",
        "azverse", "pacifica", "lighter",
        "edgex", "hibachi", "aftermath",
        "ondoperps", "qfex", "raydium",
        "reya", "rise", "mexc", "phemex",
        "vestmarkets", "unknown",
    ):
        assert (
            w.uses_agent_ladder_planning(exchange)
            == uses_agent_ladder_planning(exchange)
        )
    assert uses_agent_ladder_planning("azverse")
    assert uses_agent_ladder_planning("pacifica")
    assert uses_agent_ladder_planning("lighter")
    assert uses_agent_ladder_planning("edgex")
    assert uses_agent_ladder_planning("hibachi")


def test_preview_preserves_authoritative_plan(example):
    desk, request, plan = example

    returned, preview = w.prepare_agent_futures_ladder(
        desk, request, {"base": "ZEC"}, None
    )

    assert returned == request
    assert preview["_agent_ladder_plan"] == plan
    assert preview["allocated_volume"] == "2"
    assert preview["vwap"] == "833.00000000"
    assert preview["volume_unit"] == "ZEC"

    assert [
        (c["price"], c["size"])
        for c in preview["children"]
    ] == [
        (c["price"], c["size"])
        for c in plan["children"]
    ]

    desk.execute.assert_not_called()


def test_planning_failure_blocks_preview(example):
    desk, request, _ = example

    desk.plan_ladder.return_value = SimpleNamespace(
        success=False,
        error=SimpleNamespace(
            message="INSUFFICIENT_LADDER_VOLUME"
        ),
    )

    with pytest.raises(
        ValueError, match="INSUFFICIENT_LADDER_VOLUME"
    ):
        w.prepare_agent_futures_ladder(
            desk, request, {}, None
        )

    desk.execute.assert_not_called()


def test_confirmation_requires_agent_plan(example):
    _, request, _ = example

    assert not w.ladder_confirmation_allowed(
        request, {}
    )


def test_confirmed_plan_reaches_execution(
    example, monkeypatch
):
    desk, request, plan = example

    _, preview = w.prepare_agent_futures_ladder(
        desk, request, {}, None
    )

    stored = dict(request)
    stored["_web_ladder_preview"] = deepcopy(preview)

    forbidden = Mock(
        side_effect=AssertionError("Must not recalculate confirmed ladder")
    )

    monkeypatch.setattr(
        w, "prepare_futures_ladder", forbidden
    )

    desk.execute.return_value = SimpleNamespace(
        operation="ladder",
        exchange="nado",
        account="test",
        ladder=None,
    )

    w.execute_confirmed_futures_ladder(desk, stored)

    desk.execute.assert_called_once()
    forbidden.assert_not_called()
    desk.plan_ladder.assert_called_once()

    live = desk.execute.call_args.args[0]

    assert live["confirmed_plan"] == plan
    assert live["dry_run"] is False
    assert "_web_ladder_preview" not in live


@pytest.mark.parametrize(
    "change",
    ["child", "account", "volume", "displayed_child", "digest"],
)
def test_changed_plan_blocks_execution(
    example, monkeypatch, change
):
    desk, request, _ = example

    _, preview = w.prepare_agent_futures_ladder(
        desk, request, {}, None
    )

    stored = dict(request)
    stored["_web_ladder_preview"] = deepcopy(preview)

    saved = stored["_web_ladder_preview"]

    if change == "child":
        saved["_agent_ladder_plan"]["children"][0]["size"] = "0.9"
    elif change == "account":
        stored["account"] = "different"
    elif change == "volume":
        stored["total_volume"] = "3"
    elif change == "displayed_child":
        saved["children"][0]["price"] = "999"
    elif change == "digest":
        saved["_agent_ladder_plan"]["_confirmation_digest"] = "invalid"

    forbidden = Mock(
        side_effect=AssertionError("Must not recalculate")
    )

    monkeypatch.setattr(
        w, "prepare_futures_ladder", forbidden
    )

    status, _ = w.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert status == "changed"
    desk.execute.assert_not_called()
    forbidden.assert_not_called()


def test_exchange_constraint_change_returns_changed(example):
    desk, request, _ = example

    _, preview = w.prepare_agent_futures_ladder(
        desk, request, {}, None
    )

    stored = dict(request, _web_ladder_preview=deepcopy(preview))

    desk.execute.return_value = SimpleNamespace(
        operation="ladder",
        exchange="nado",
        account="test",
        success=False,
        ladder=None,
        error=SimpleNamespace(
            code="INVALID_REQUEST",
            message="CONFIRMED_LADDER_PLAN_CHANGED: Confirm again.",
        ),
    )

    status, _ = w.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert status == "changed"
    desk.execute.assert_called_once()



def test_webtrade_delegates_to_shared_policy(monkeypatch):
    from plugins.trade import tradedesk

    policy = Mock(return_value=True)

    monkeypatch.setattr(
        tradedesk,
        "uses_agent_ladder_planning",
        policy,
    )

    assert w.uses_agent_ladder_planning("test-exchange") is True
    policy.assert_called_once_with("test-exchange")

    policy.reset_mock()
    policy.return_value = False

    assert w.uses_agent_ladder_planning("test-exchange") is False
    policy.assert_called_once_with("test-exchange")
