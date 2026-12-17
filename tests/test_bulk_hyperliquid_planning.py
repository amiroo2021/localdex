from decimal import Decimal
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_bulk_agent as bulk
from plugins.trade.agents import x_hyperliquid_agent as hl


D = Decimal


def ladder_request(exchange):
    return {
        "operation": "plan_ladder",
        "exchange": exchange,
        "account": "test",
        "symbol": "ZEC",
        "side": "sell",
        "distribution": "half_gaussian",
        "order_count": 10,
        "total_volume": "20",
        "start_price": "666",
        "end_price": "1000",
    }


@pytest.fixture
def bulk_adapter(monkeypatch):
    row = {
        "symbol": "ZEC",
        "tickSize": "0.001",
        "sizeIncrement": "0.00000001",
        "minNotional": "40",
        "status": "TRADING",
    }

    monkeypatch.setattr(
        bulk,
        "_lookup_credentials",
        lambda *a, **k: {"account": "test"},
    )

    monkeypatch.setattr(
        bulk,
        "_find_market",
        lambda *a, **k: row,
    )

    submit = Mock(
        side_effect=AssertionError(
            "Planning must not submit orders"
        )
    )

    monkeypatch.setattr(
        bulk,
        "_submit_order_with_retries",
        submit,
    )

    yield bulk, row

    submit.assert_not_called()


@pytest.fixture
def hyperliquid_adapter(monkeypatch):
    candidate = {
        "route_symbol": "ZEC",
        "public_symbol": "ZEC",
        "display_name": "ZEC",
        "size_increment": "0.001",
        "sz_decimals": 3,
    }

    monkeypatch.setattr(
        hl,
        "_lookup_credentials",
        lambda *a, **k: ("test-wallet", None),
    )

    monkeypatch.setattr(
        hl,
        "_fetch_perp_market_candidates",
        lambda *a, **k: [candidate],
    )

    monkeypatch.setattr(
        hl,
        "_resolve_instrument_candidate",
        lambda *a, **k: (candidate, None),
    )

    monkeypatch.setattr(
        hl,
        "_candidate_sz_decimals",
        lambda *a, **k: 3,
    )

    client = Mock(
        side_effect=AssertionError(
            "Planning must not construct trading client"
        )
    )

    monkeypatch.setattr(
        hl,
        "_build_exchange_client",
        client,
    )

    yield hl, candidate

    client.assert_not_called()


def check_plan(response, req):
    assert response.success, response
    assert response.operation == "plan_ladder"
    assert response.exchange == req["exchange"]
    assert response.account == req["account"]

    plan = response.data["plan"]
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
    assert D(str(plan["vwap"])) == notional / allocated

    assert all(p > 0 for p in prices)
    assert all(q > 0 for q in sizes)

    return plan


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_bulk_plan(bulk_adapter, distribution):
    agent, row = bulk_adapter
    req = ladder_request("bulk")
    req["distribution"] = distribution

    plan = check_plan(agent.execute(req), req)

    from plugins.trade.ladder_math import prepare_futures_ladder_plan

    central = prepare_futures_ladder_plan(
        req, agent.ladder_constraints(req)
    )

    expected = [
        (D(str(c["price"])), D(str(c["size"])))
        for c in central["children"]
    ]

    actual = [
        (D(str(c["price"])), D(str(c["size"])))
        for c in plan["children"]
    ]

    assert actual == expected

    for price, size in actual:
        assert price % D(row["tickSize"]) == 0
        assert size % D(row["sizeIncrement"]) == 0
        assert price * size >= D(row["minNotional"])


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_hyperliquid_plan(
    hyperliquid_adapter,
    distribution,
):
    agent, candidate = hyperliquid_adapter
    req = ladder_request("hyperliquid")
    req["distribution"] = distribution

    plan = check_plan(agent.execute(req), req)

    from plugins.trade.ladder_math import prepare_futures_ladder_plan

    central = prepare_futures_ladder_plan(
        req, agent.ladder_constraints(req)
    )

    expected = [
        {
            "limit_px": c["price"],
            "sz": c["size"],
        }
        for c in central["children"]
    ]

    actual = [
        (D(str(c["price"])), D(str(c["size"])))
        for c in plan["children"]
    ]

    assert actual == [
        (D(str(c["limit_px"])), D(str(c["sz"])))
        for c in expected
    ]


@pytest.mark.parametrize(
    "fixture_name,exchange",
    [
        ("bulk_adapter", "bulk"),
        ("hyperliquid_adapter", "hyperliquid"),
    ],
)

def test_insufficient_volume(
    request, fixture_name, exchange
):
    agent, _ = request.getfixturevalue(fixture_name)
    req = ladder_request(exchange)
    req["total_volume"] = "0.000001"

    response = agent.execute(req)

    assert not response.success
    assert response.operation == "plan_ladder"


@pytest.mark.parametrize(
    "fixture_name,exchange",
    [
        ("bulk_adapter", "bulk"),
        ("hyperliquid_adapter", "hyperliquid"),
    ],
)
@pytest.mark.parametrize("field", ["price", "size"])
def test_changed_confirmed_children_block_execution(
    request, fixture_name, exchange, field
):
    agent, _ = request.getfixturevalue(fixture_name)
    req = ladder_request(exchange)

    plan = check_plan(agent.execute(req), req)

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


def test_hyperliquid_missing_increment(
    hyperliquid_adapter,
):
    agent, candidate = hyperliquid_adapter
    candidate.pop("size_increment")

    response = agent.execute(
        ladder_request("hyperliquid")
    )

    assert not response.success
    assert response.operation == "plan_ladder"
    assert "INVALID_SIZE_INCREMENT" in str(response)


def test_bulk_missing_increment(bulk_adapter):
    agent, row = bulk_adapter
    row.pop("sizeIncrement")

    response = agent.execute(
        ladder_request("bulk")
    )

    assert not response.success
    assert response.operation == "plan_ladder"
    assert "INVALID_SIZE_INCREMENT" in str(response)
