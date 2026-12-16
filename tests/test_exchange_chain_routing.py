from decimal import Decimal
from types import SimpleNamespace

import pytest

from plugins.trade.summative_protection import (
    ProtectionTarget,
    ProtectionPlan,
)
from plugins.trade.summative_protection_exec import (
    read_positions,
    fetch_ticks_for_plan,
    build_request,
)


@pytest.mark.parametrize(
    "chain",
    ["ARBITRUM", "ROBINHOOD", ""],
)
def test_protection_chain_routing(chain):

    class Desk:
        def execute(self, request):
            if chain:
                assert request["chain"] == chain
            else:
                assert "chain" not in request

            if request["operation"] == "resolve_instrument":
                return SimpleNamespace(
                    success=True,
                    instrument=SimpleNamespace(
                        price_increment="0.01"
                    ),
                )

            assert request["operation"] == "positions_orders"

            return SimpleNamespace(
                success=True,
                data={},
                positions=[
                    SimpleNamespace(
                        symbol="VVV",
                        exchange_instrument="VVV",
                        side="short",
                        size="10",
                        entry_price="30",
                        mark="29",
                        tp=None,
                        sl=None,
                    )
                ],
            )

    desk = Desk()

    targets, error = read_positions(
        desk, "lighter", "test", chain=chain
    )

    assert error is None
    assert len(targets) == 1

    target = targets[0]

    assert target.chain == chain
    assert target.account == "test"

    target.tick = Decimal("0.01")
    target.rounded_price = Decimal("25")

    plan = ProtectionPlan(
        operation="set_tp",
        instrument_key="VVV",
        direction="short",
        requested_price=Decimal("25"),
        rounded_price=Decimal("25"),
        tick=Decimal("0.01"),
        targets=[target],
    )

    ticks = fetch_ticks_for_plan(desk, plan)
    assert list(ticks.values()) == [Decimal("0.01")]

    request = build_request(plan, target)

    assert request["account"] == "test"
    assert request["operation"] == "set_tp"

    if chain:
        assert request["chain"] == chain
    else:
        assert "chain" not in request


def test_partial_position_read_rejected():

    class Desk:
        def execute(self, request):
            return SimpleNamespace(
                success=True,
                data={"positions_partial": True},
                positions=[],
            )

    targets, error = read_positions(
        Desk(), "lighter", "test", chain="ROBINHOOD"
    )

    assert targets == []
    assert error


@pytest.mark.parametrize(
    "operation,handler",
    [
        ("positions_orders", "_positions_orders"),
        ("resolve_instrument", "_execute_resolve_instrument"),
        ("set_tp", "_execute_set_tpsl"),
        ("set_sl", "_execute_set_tpsl"),
        ("close_position", "_execute_close_position"),
    ],
)
@pytest.mark.parametrize(
    "requested_chain,allowed",
    [
        ("ARBITRUM", True),
        ("ROBINHOOD", False),
        ("", True),
    ],
)
def test_lighter_actual_chain_enforcement(
    monkeypatch, operation, handler, requested_chain, allowed
):
    from plugins.trade.agents import x_lighter_agent as agent

    monkeypatch.setattr(
        agent,
        "_lookup_credentials",
        lambda account: {"chain": "ARBITRUM"},
    )

    calls = []
    sentinel = object()

    def fake_handler(request, **kwargs):
        calls.append(request)
        return sentinel

    monkeypatch.setattr(agent, handler, fake_handler)

    request = {
        "operation": operation,
        "exchange": "lighter",
        "account": "test",
        "symbol": "VVV",
        "dry_run": False,
    }

    if requested_chain:
        request["chain"] = requested_chain

    response = agent.execute(request)

    if allowed:
        assert response is sentinel
        assert calls == [request]
    else:
        assert not response.success
        assert response.error.code == "ACCOUNT_CHAIN_MISMATCH"
        assert calls == []
