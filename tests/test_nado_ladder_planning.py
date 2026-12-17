from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_nado_agent as n


@pytest.fixture
def environment(monkeypatch):
    # Synthetic instrument properties.
    # These are not verified live Nado values.
    meta = {
        "symbol": "ZEC-PERP",
        "product_id": 99,
        "type": "perp",
        "price_increment_x18": 10**16,
        "size_increment": 10**15,
        "min_size": 100 * 10**18,
        "tick_size": D("0.01"),
        "qty_step": D("0.001"),
        "min_notional": D("100"),
        "trading_status": "live",
    }

    credentials = {
        "account": "test",
        "owner": "0x" + "0" * 40,
        "private_key": "",
        "gateway_url": n.DEFAULT_GATEWAY_REST,
    }

    monkeypatch.setattr(
        n, "_lookup_credentials",
        lambda account: credentials,
    )

    monkeypatch.setattr(
        n, "_resolve_symbol_meta",
        lambda credentials, symbol, **kwargs: meta,
    )

    forbidden = {}

    for name in (
        "_require_signer",
        "_ensure_contracts",
        "_place_limit_child",
        "_gateway_query",
        "_http_json",
    ):
        guard = Mock(
            side_effect=AssertionError(
                f"Planning must not call {name}"
            )
        )
        monkeypatch.setattr(n, name, guard)
        forbidden[name] = guard

    yield meta

    for guard in forbidden.values():
        guard.assert_not_called()


def request(**changes):
    result = {
        "operation": "plan_ladder",
        "exchange": n.name,
        "account": "test",
        "symbol": "ZEC-PERP",
        "side": "sell",
        "distribution": "half_gaussian",
        "order_count": 50,
        "total_volume": "20",
        "start_price": "666",
        "end_price": "1000",
    }

    result.update(changes)
    return result


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_planning_matches_execution_math(
    environment, distribution, side
):
    start, end = (
        ("666", "1000")
        if side == "sell"
        else ("1000", "666")
    )

    req = request(
        distribution=distribution,
        side=side,
        start_price=start,
        end_price=end,
    )

    response = n.execute(req)

    assert response.success, response.to_dict()

    assert response.operation == "plan_ladder"
    assert response.exchange == n.name
    assert response.account == "test"

    plan = response.data["plan"]

    from plugins.trade.ladder_math import (
        confirmed_futures_children,
    )

    prices, sizes = confirmed_futures_children(
        plan,
        req,
        n._nado_ladder_constraint_snapshot(environment),
    )

    assert len(plan["children"]) == 50

    assert [
        D(child["price"])
        for child in plan["children"]
    ] == prices

    assert [
        D(child["size"])
        for child in plan["children"]
    ] == sizes

    assert D(plan["allocated_volume"]) == sum(sizes)

    assert (
        D(plan["allocated_volume"])
        + D(plan["unallocated_volume"])
        == D("20")
    )

    notional = sum(
        p * q for p, q in zip(prices, sizes)
    )

    assert D(plan["estimated_notional"]) == notional

    assert D(plan["vwap"]) == notional / sum(sizes)

    for price, size in zip(prices, sizes):
        assert price % environment["tick_size"] == 0
        assert size % environment["qty_step"] == 0
        assert price * size >= environment["min_notional"]


def test_insufficient_volume(environment):
    response = n.execute(
        request(total_volume="6.25")
    )

    assert not response.success
    assert response.error.code == "INVALID_LADDER_PLAN"
    assert "INSUFFICIENT_LADDER_VOLUME" in (
        response.error.message
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"order_count": 0},
        {"total_volume": "0"},
        {"total_volume": "-1"},
        {"total_volume": "NaN"},
        {"start_price": "0"},
        {"end_price": "500"},
        {"side": "invalid"},
        {"distribution": "invalid"},
    ],
)
def test_invalid_parameters(environment, changes):
    response = n.execute(request(**changes))

    assert not response.success
    assert response.operation == "plan_ladder"


def test_instrument_properties(environment):
    response = n.execute(request())

    assert response.success

    instrument = response.data["plan"]["instrument"]

    assert instrument["symbol"] == "ZEC-PERP"
    assert D(instrument["price_increment"]) == D("0.01")
    assert D(instrument["size_increment"]) == D("0.001")
    assert D(instrument["minimum_size"]) == D("0.001")
    assert D(instrument["minimum_notional"]) == D("100")


def test_unknown_account(monkeypatch):
    monkeypatch.setattr(
        n, "_lookup_credentials",
        lambda account: None,
    )

    response = n.execute(request())

    assert not response.success
    assert response.error.code == "ACCOUNT_NOT_FOUND"



def test_confirmed_plan_matches(environment):
    from plugins.trade.ladder_math import (
        confirmed_futures_children,
    )

    req = request()
    response = n.execute(req)

    assert response.success

    plan = response.data["plan"]

    prices, sizes = confirmed_futures_children(
        plan,
        req,
        n._nado_ladder_constraint_snapshot(environment),
    )

    assert len(prices) == len(sizes) == len(plan["children"])
    assert sum(sizes) == D(plan["allocated_volume"])


@pytest.mark.parametrize(
    "change",
    [
        "symbol",
        "side",
        "distribution",
        "product_id",
        "price",
        "size",
        "count",
    ],
)
def test_changed_plan_rejected_before_signing(
    environment, change
):
    from copy import deepcopy

    response = n.execute(request())
    assert response.success

    plan = deepcopy(response.data["plan"])

    if change == "symbol":
        plan["symbol"] = "BTC-PERP"
    elif change == "side":
        plan["side"] = "buy"
    elif change == "distribution":
        plan["distribution"] = "uniform"
    elif change == "product_id":
        plan["instrument"]["product_id"] = -1
    elif change == "price":
        plan["children"][0]["price"] = "9999"
    elif change == "size":
        plan["children"][0]["size"] = "9999"
    elif change == "count":
        plan["children"].pop()

    result = n.execute(
        request(
            operation="ladder",
            confirmed_plan=plan,
        )
    )

    assert not result.success

    assert "CONFIRMED_LADDER_PLAN_CHANGED" in (
        result.error.message
    )



def test_missing_confirmed_plan_rejected(environment):
    result = n.execute(request(operation="ladder"))

    assert not result.success
    assert "CONFIRMED_LADDER_PLAN_REQUIRED" in (
        result.error.message
    )


@pytest.mark.parametrize(
    "key",
    ["tick_size", "qty_step", "min_notional"],
)
def test_missing_instrument_constraints(environment, key):
    environment.pop(key)

    result = n.execute(request())

    assert not result.success
    assert "INCOMPLETE_INSTRUMENT_CONSTRAINTS" in (
        result.error.message
    )


def test_incomplete_exchange_metadata(environment):
    environment["ladder_constraints_complete"] = False

    result = n.execute(request())

    assert not result.success
    assert "INCOMPLETE_INSTRUMENT_CONSTRAINTS" in (
        result.error.message
    )


@pytest.mark.parametrize(
    "key,value",
    [
        ("tick_size", D("0")),
        ("qty_step", D("0")),
        ("min_notional", D("-1")),
        ("tick_size", D("NaN")),
    ],
)
def test_invalid_instrument_constraints(
    environment, key, value
):
    environment[key] = value

    result = n.execute(request())

    assert not result.success
    assert "INVALID_INSTRUMENT_CONSTRAINTS" in (
        result.error.message
    )


def test_confirmed_execution_requests_fresh_metadata(
    environment, monkeypatch
):
    response = n.execute(request())
    assert response.success

    plan = response.data["plan"]
    calls = []

    def resolve(credentials, symbol, **kwargs):
        calls.append(kwargs)

        changed = dict(environment)
        changed["product_id"] = 100

        return changed

    monkeypatch.setattr(n, "_resolve_symbol_meta", resolve)

    result = n.execute(
        request(
            operation="ladder",
            confirmed_plan=plan,
        )
    )

    assert not result.success
    assert calls == [{"force_refresh": True}]

    assert "CONFIRMED_LADDER_PLAN_CHANGED" in (
        result.error.message
    )


def test_confirmed_execution_does_not_recalculate(
    environment, monkeypatch
):
    response = n.execute(request())
    assert response.success

    plan = response.data["plan"]

    forbidden = Mock(
        side_effect=AssertionError("Confirmed ladder recalculated")
    )

    from plugins.trade import ladder_math

    monkeypatch.setattr(
        ladder_math, "compute_futures_ladder", forbidden
    )

    # Stop at the signing boundary. No order submission.
    signer = Mock(
        side_effect=ValueError("Synthetic missing signer")
    )

    monkeypatch.setattr(n, "_require_signer", signer)

    result = n.execute(
        request(
            operation="ladder",
            confirmed_plan=plan,
        )
    )

    assert not result.success
    assert result.error.code == "MISSING_PRIVATE_KEY"
    signer.assert_called_once()
    forbidden.assert_not_called()


@pytest.mark.parametrize(
    "key,value",
    [
        ("tick_size", D("0.02")),
        ("qty_step", D("0.002")),
        ("min_notional", D("200")),
        ("trading_status", "halted"),
        ("price_increment_x18", 2 * 10**16),
        ("size_increment", 2 * 10**15),
        ("min_size", 200 * 10**18),
    ],
)
def test_changed_constraints_rejected_without_recalculation(
    environment, monkeypatch, key, value
):
    response = n.execute(request())
    assert response.success

    plan = response.data["plan"]

    environment[key] = value

    forbidden = Mock(
        side_effect=AssertionError("Must not recalculate")
    )

    from plugins.trade import ladder_math

    monkeypatch.setattr(
        ladder_math, "compute_futures_ladder", forbidden
    )

    result = n.execute(
        request(
            operation="ladder",
            confirmed_plan=plan,
        )
    )

    assert not result.success

    assert "CONFIRMED_LADDER_PLAN_CHANGED" in (
        result.error.message
    )

    forbidden.assert_not_called()
