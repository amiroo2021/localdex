from decimal import Decimal
from unittest.mock import Mock
import json

import pytest

from plugins.trade.agents import x_apex_agent as apex
from plugins.trade.agents import x_arcus_agent as arcus

D = Decimal


def ladder_request(exchange):
    return {
        "operation": "plan_ladder",
        "exchange": exchange,
        "account": "TEST",
        "symbol": "SOL-USDT" if exchange == "apex" else "SOL",
        "side": "sell",
        "distribution": "half_gaussian",
        "order_count": 10,
        "total_volume": "100",
        "start_price": "499.990",
        "end_price": "500.020",
    }


@pytest.fixture
def apex_adapter(monkeypatch):
    meta = {
        "symbol": "SOL-USDT",
        "tickSize": "0.001",
        "stepSize": "0.001",
        "minOrderSize": "0.001",
        "maxOrderSize": "100",
        "minOrderNotional": "10",
    }

    client = Mock()

    monkeypatch.setattr(
        apex, "_resolve_credentials",
        lambda account: ({"account": account}, None),
    )

    monkeypatch.setattr(
        apex, "_client_for_credentials",
        lambda credentials: client,
    )

    monkeypatch.setattr(
        apex, "_apex_fetch_supported_markets",
        lambda client: [meta],
    )

    monkeypatch.setattr(
        apex, "_apex_resolve_symbol",
        lambda symbol, markets: meta,
    )

    guard = Mock(
        side_effect=AssertionError(
            "Trading context must not be prepared"
        )
    )

    monkeypatch.setattr(
        apex, "_apex_prepare_trading_context", guard
    )

    client.create_order_v3.side_effect = AssertionError(
        "Unexpected order submission"
    )

    client.create_batch_orders_v3.side_effect = AssertionError(
        "Unexpected batch submission"
    )

    yield apex, meta

    guard.assert_not_called()
    client.create_order_v3.assert_not_called()
    client.create_batch_orders_v3.assert_not_called()


@pytest.fixture
def arcus_adapter(monkeypatch):
    market = {
        "market_id": 123,
        "display_symbol": "SOL",
        "tick_size": D("0.001"),
        "step_size": D("0.001"),
        "size_precision": 3,
        "price_precision": 3,
        "min_notional": D("10"),
        "min_order_size": D("0.001"),
        "max_order_size": D("100"),
        "price_tick_tiers": [
            (D("500"), D("0.001")),
            (None, D("0.01")),
        ],
    }

    monkeypatch.setattr(
        arcus, "_lookup_credentials",
        lambda account: {"account": account},
    )

    monkeypatch.setattr(
        arcus, "_resolve_market",
        lambda symbol: market,
    )

    guard = Mock(
        side_effect=AssertionError(
            "Unexpected Arcus batch submission"
        )
    )

    monkeypatch.setattr(
        arcus, "_submit_arcus_ladder_batch", guard
    )

    yield arcus, market

    guard.assert_not_called()


def check_plan(response, req):
    assert response.success, response
    assert response.operation == "plan_ladder"
    assert response.account == req["account"]
    assert response.exchange == req["exchange"]

    plan = response.data["plan"]

    # Plans must be JSON serializable for both frontends.
    json.dumps(plan)

    children = plan["children"]

    assert len(children) == req["order_count"]

    prices = [D(str(c["price"])) for c in children]
    sizes = [D(str(c["size"])) for c in children]

    allocated = sum(sizes, D("0"))
    notional = sum(
        (p * q for p, q in zip(prices, sizes)),
        D("0"),
    )

    assert allocated > 0
    assert allocated <= D(req["total_volume"])
    assert allocated == D(str(plan["allocated_volume"]))
    assert notional == D(str(plan["estimated_notional"]))
    assert notional / allocated == D(str(plan["vwap"]))

    assert all(
        D(req["start_price"]) <= p <= D(req["end_price"])
        for p in prices
    )

    assert all(q > 0 for q in sizes)

    return plan


@pytest.mark.parametrize(
    "fixture_name,exchange",
    [
        ("apex_adapter", "apex"),
        ("arcus_adapter", "arcus"),
    ],
)
@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_authoritative_plan(
    request, fixture_name, exchange, distribution
):
    agent, meta = request.getfixturevalue(fixture_name)

    req = ladder_request(exchange)
    req["distribution"] = distribution

    plan = check_plan(agent.execute(req), req)

    assert plan["instrument"]["account"] == "TEST"

    for child in plan["children"]:
        price = D(str(child["price"]))
        size = D(str(child["size"]))

        assert size % D("0.001") == 0
        assert price * size >= D("10")
        assert D("0.001") <= size <= D("100")

        if exchange == "arcus":
            tick = (
                D("0.001") if price < D("500")
                else D("0.01")
            )
        else:
            tick = D("0.001")

        assert price % tick == 0


@pytest.mark.parametrize(
    "fixture_name,exchange",
    [
        ("apex_adapter", "apex"),
        ("arcus_adapter", "arcus"),
    ],
)
def test_insufficient_volume(
    request, fixture_name, exchange
):
    agent, _ = request.getfixturevalue(fixture_name)

    req = ladder_request(exchange)
    req["total_volume"] = "0.001"

    response = agent.execute(req)

    assert not response.success
    assert response.operation == "plan_ladder"


@pytest.mark.parametrize(
    "fixture_name,exchange",
    [
        ("apex_adapter", "apex"),
        ("arcus_adapter", "arcus"),
    ],
)
@pytest.mark.parametrize(
    "field", ["price", "size", "account"]
)
def test_changed_plan_blocks_execution(
    request, fixture_name, exchange, field
):
    agent, _ = request.getfixturevalue(fixture_name)

    req = ladder_request(exchange)
    plan = check_plan(agent.execute(req), req)

    if field == "account":
        plan["instrument"]["account"] = "OTHER"
    else:
        plan["children"][0][field] = str(
            D(str(plan["children"][0][field])) + D("1")
        )

    req["operation"] = "ladder"
    req["confirmed_plan"] = plan
    req["dry_run"] = False

    response = agent.execute(req)

    assert not response.success
    assert response.operation == "ladder"
    assert "CONFIRMED_LADDER_PLAN_CHANGED" in str(response)


def test_arcus_changed_market_id(arcus_adapter):
    agent, market = arcus_adapter

    req = ladder_request("arcus")
    plan = check_plan(agent.execute(req), req)

    market["market_id"] = 456

    req["operation"] = "ladder"
    req["confirmed_plan"] = plan
    req["dry_run"] = False

    response = agent.execute(req)

    assert not response.success
    assert "CONFIRMED_LADDER_PLAN_CHANGED" in str(response)


@pytest.mark.parametrize(
    "fixture_name,exchange",
    [
        ("apex_adapter", "apex"),
        ("arcus_adapter", "arcus"),
    ],
)
def test_single_child_rejected(
    request, fixture_name, exchange
):
    agent, _ = request.getfixturevalue(fixture_name)

    req = ladder_request(exchange)
    req["order_count"] = 1

    response = agent.execute(req)

    assert not response.success
    assert response.operation == "plan_ladder"


def test_arcus_tick_tiers_serialization(arcus_adapter):
    agent, _ = arcus_adapter

    req = ladder_request("arcus")
    plan = check_plan(agent.execute(req), req)

    assert plan["instrument"]["price_tick_tiers"] == [
        ["500", "0.001"],
        [None, "0.01"],
    ]

    assert plan["instrument"]["market_id"] == 123
