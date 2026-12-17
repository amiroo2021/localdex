from decimal import Decimal
from unittest.mock import Mock

import pytest

from test_bulk_hyperliquid_planning import (
    bulk_adapter,
    hyperliquid_adapter,
    ladder_request as bulk_hl_request,
)

from test_apex_arcus_planning import (
    apex_adapter,
    arcus_adapter,
    ladder_request as apex_arcus_request,
)

from plugins.trade.ladder_math import (
    prepare_futures_ladder_plan,
    confirmed_futures_children,
)

from plugins.trade.tradedesk import TradeDesk


@pytest.mark.parametrize(
    "exchange,fixture_name",
    [
        ("bulk", "bulk_adapter"),
        ("hyperliquid", "hyperliquid_adapter"),
        ("apex", "apex_adapter"),
        ("arcus", "arcus_adapter"),
    ],
)
@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("count", [10, 50, 100])
def test_exact_central_equivalence(
    request, exchange, fixture_name,
    distribution, side, count,
):
    agent, meta = request.getfixturevalue(fixture_name)

    if exchange in {"bulk", "hyperliquid"}:
        req = bulk_hl_request(exchange)
        start, end = "666", "1000"
        total = Decimal(count) * Decimal("3")
    else:
        req = apex_arcus_request(exchange)
        start, end = "499.990", "500.020"
        total = Decimal(count) * Decimal("3")

    if side == "buy":
        start, end = end, start

    req.update(
        distribution=distribution,
        side=side,
        order_count=count,
        total_volume=str(total),
        start_price=start,
        end_price=end,
    )

    # Existing exchange implementation is the reference.
    legacy = agent.execute(req)

    assert legacy.success, legacy

    expected = legacy.data["plan"]

    # New centralized implementation.
    instrument = agent.ladder_constraints(req)

    actual = prepare_futures_ladder_plan(
        req, instrument
    )

    expected_children = [
        (
            Decimal(str(child["price"])),
            Decimal(str(child["size"])),
        )
        for child in expected["children"]
    ]

    prices, sizes = confirmed_futures_children(
        actual, req, instrument
    )

    actual_children = list(zip(prices, sizes))

    assert actual_children == expected_children

    assert len(actual_children) == count

    for field in (
        "allocated_volume",
        "unallocated_volume",
        "estimated_notional",
        "vwap",
    ):
        assert Decimal(str(actual[field])) == Decimal(
            str(expected[field])
        ), field

    # Arcus native encoding must not require rounding.
    if exchange == "arcus":
        tick = Decimal(instrument["price_increment"])
        step = Decimal(instrument["size_increment"])

        for price, size in actual_children:
            assert price % tick == 0
            assert size % step == 0


@pytest.mark.parametrize(
    "exchange,fixture_name",
    [
        ("bulk", "bulk_adapter"),
        ("hyperliquid", "hyperliquid_adapter"),
        ("apex", "apex_adapter"),
        ("arcus", "arcus_adapter"),
    ],
)
def test_central_constraints_fail_closed(
    request, exchange, fixture_name,
):
    agent, _ = request.getfixturevalue(fixture_name)

    if exchange in {"bulk", "hyperliquid"}:
        req = bulk_hl_request(exchange)
    else:
        req = apex_arcus_request(exchange)

    instrument = agent.ladder_constraints(req)

    plan = prepare_futures_ladder_plan(
        req, instrument
    )

    changed = dict(instrument)
    changed["minimum_notional"] = "999999"

    with pytest.raises(
        ValueError,
        match="CONFIRMED_LADDER_PLAN_CHANGED",
    ):
        confirmed_futures_children(
            plan, req, changed
        )


@pytest.mark.parametrize(
    "exchange,fixture_name",
    [
        ("bulk", "bulk_adapter"),
        ("hyperliquid", "hyperliquid_adapter"),
        ("apex", "apex_adapter"),
        ("arcus", "arcus_adapter"),
    ],
)
def test_tradedesk_central_routing(
    request, exchange, fixture_name, monkeypatch,
):
    import plugins.trade.tradedesk as routing

    agent, _ = request.getfixturevalue(fixture_name)

    if exchange in {"bulk", "hyperliquid"}:
        req = bulk_hl_request(exchange)
    else:
        req = apex_arcus_request(exchange)

    # Enable the migration only inside this offline test.
    monkeypatch.setattr(
        routing,
        "uses_agent_ladder_planning",
        lambda value: value == exchange,
    )

    desk = Mock()
    desk._agents = {exchange: agent}

    desk.execute.side_effect = AssertionError(
        "Legacy exchange planning forbidden"
    )

    response = TradeDesk.plan_ladder(desk, req)

    assert response.success, response
    assert len(response.data["plan"]["children"]) == 10

    desk.execute.assert_not_called()
