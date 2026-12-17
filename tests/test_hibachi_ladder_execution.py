"""Offline Hibachi native ladder execution regression tests."""

from decimal import Decimal
from unittest.mock import Mock
import socket
import urllib.error

import pytest

from plugins.trade.agents import x_hibachi_agent as agent


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("External network forbidden")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)


@pytest.fixture
def venue(monkeypatch):
    credentials = {
        "account": "test",
        "account_id": "123",
        "api_key": "synthetic",
        "private_key": "synthetic",
    }

    descriptor = {
        "id": 1,
        "underlying_decimals": 8,
        "settlement_decimals": 6,
        "symbol": "BTC/USDT-P",
        "tick_size": "0.1",
        "step_size": "0.001",
        "min_order_size": "0.001",
        "min_notional": "0",
    }

    orders = {}

    monkeypatch.setattr(
        agent, "_lookup_credentials",
        Mock(return_value=credentials),
    )
    monkeypatch.setattr(
        agent, "_set_current_credentials",
        Mock(return_value=None),
    )
    monkeypatch.setattr(
        agent._MarketCache, "get",
        Mock(return_value={}),
    )
    monkeypatch.setattr(
        agent, "_resolve_canonical_instrument",
        Mock(return_value=descriptor),
    )

    def build_payload(**kwargs):
        children = kwargs["order_requests"]

        orders.clear()

        for i, child in enumerate(children, 1):
            orders[i] = {
                "orderId": i,
                "symbol": descriptor["symbol"],
                "side": kwargs["side"],
                "price": str(child["price"]),
                "quantity": str(child["quantity"]),
            }

        return {"orders": children}

    def submit(credentials, payload):
        return [
            {"orderId": i, "status": "accepted"}
            for i in orders
        ]

    build = Mock(side_effect=build_payload)
    submission = Mock(side_effect=submit)
    fetch = Mock(side_effect=lambda creds, oid: orders.get(oid))

    monkeypatch.setattr(
        agent, "_build_hibachi_ladder_payload", build
    )
    monkeypatch.setattr(
        agent, "_submit_order_batch", submission
    )
    monkeypatch.setattr(
        agent, "_fetch_order_by_id", fetch
    )

    open_orders = Mock(return_value=[])
    history = Mock(return_value=[])
    sleep = Mock()

    monkeypatch.setattr(
        agent, "_fetch_open_orders", open_orders
    )
    monkeypatch.setattr(
        agent, "_fetch_recent_order_history", history
    )
    monkeypatch.setattr(agent.time, "sleep", sleep)

    return {
        "descriptor": descriptor,
        "credentials": credentials,
        "build": build,
        "submit": submission,
        "fetch": fetch,
        "orders": orders,
        "open": open_orders,
        "history": history,
        "sleep": sleep,
    }


def execute(count=10, distribution="uniform", side="buy", **overrides):
    request = {
        "symbol": "BTC",
        "side": side,
        "distribution": distribution,
        "order_count": count,
        "total_volume": "100",
        "start_price": "60000" if side == "buy" else "50000",
        "end_price": "50000" if side == "buy" else "60000",
    }

    request.update(overrides)

    request.update(
        exchange="hibachi",
        account="test",
        operation="ladder",
    )

    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    try:
        snapshot = agent.ladder_constraints(request)

        request["confirmed_plan"] = (
            prepare_futures_ladder_plan(
                request, snapshot
            )
        )
    except ValueError:
        # Invalid requests remain unconfirmed.
        # The existing rejection test must still
        # verify that nothing reaches submission.
        pass

    return agent._ladder("test", request)


def assert_counts(result, accepted, rejected, uncertain, not_attempted):
    ladder = result.ladder

    assert ladder.accepted_child_count == accepted
    assert ladder.rejected_child_count == rejected
    assert ladder.uncertain_child_count == uncertain
    assert ladder.not_attempted_child_count == not_attempted

    assert (
        accepted + rejected + uncertain + not_attempted
        == ladder.requested_order_count
    )


@pytest.mark.parametrize("count", [2, 10, 25, 50, 100, 200])
@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_native_batch_success(venue, count, distribution):
    result = execute(count=count, distribution=distribution)

    assert result.success
    assert result.ladder.status == "success"
    assert result.ladder.verified
    assert result.ladder.batch_count == 1
    assert_counts(result, count, 0, 0, 0)

    assert len(result.ladder.child_order_ids) == count
    assert venue["submit"].call_count == 1
    assert venue["fetch"].call_count == count


def test_sell_ladder(venue):
    result = execute(side="sell")

    assert result.success
    assert result.ladder.verified


def test_reordered_response(venue):
    venue["submit"].side_effect = lambda creds, payload: [
        {"orderId": i, "status": "accepted"}
        for i in reversed(list(venue["orders"]))
    ]

    result = execute()

    assert result.success
    assert result.ladder.verified
    assert_counts(result, 10, 0, 0, 0)


def test_wrapped_response(venue):
    venue["submit"].side_effect = lambda creds, payload: {
        "orders": [
            {"orderId": i, "status": "accepted"}
            for i in venue["orders"]
        ]
    }

    result = execute()

    assert result.success
    assert result.ladder.verified


@pytest.mark.parametrize("count", [10, 50, 100, 200])
def test_verification_delayed(venue, count):
    venue["fetch"].side_effect = None
    venue["fetch"].return_value = None

    result = execute(count=count)

    assert result.success
    assert result.ladder.status == "submitted"
    assert not result.ladder.verified
    assert_counts(result, count, 0, 0, 0)

    assert venue["submit"].call_count == 1
    assert len(result.ladder.child_order_ids) == count


def test_verification_exception(venue):
    venue["fetch"].side_effect = TimeoutError("read timeout")

    result = execute()

    assert result.success
    assert result.ladder.status == "submitted"
    assert not result.ladder.verified
    assert_counts(result, 10, 0, 0, 0)


def test_wrong_readback_id(venue):
    def wrong_id(creds, oid):
        return {
            **venue["orders"][oid],
            "orderId": oid + 1000,
        }

    venue["fetch"].side_effect = wrong_id

    result = execute()

    assert result.success
    assert not result.ladder.verified
    assert result.ladder.status == "submitted"


def test_wrong_readback_quantity(venue):
    def wrong_quantity(creds, oid):
        return {
            **venue["orders"][oid],
            "quantity": "999",
        }

    venue["fetch"].side_effect = wrong_quantity

    result = execute()

    assert result.success
    assert not result.ladder.verified


def test_partial_rejection(venue):
    venue["submit"].side_effect = None
    venue["submit"].return_value = [
        {"orderId": i, "status": "accepted"}
        for i in range(1, 8)
    ] + [{"status": "failed"}] * 3

    result = execute()

    assert not result.success
    assert result.ladder.status == "partial"
    assert result.ladder.partial
    assert_counts(result, 7, 3, 0, 0)


def test_all_rejected(venue):
    venue["submit"].side_effect = None
    venue["submit"].return_value = [
        {"status": "failed"}
    ] * 10

    result = execute()

    assert not result.success
    assert result.ladder.status == "failed"
    assert_counts(result, 0, 10, 0, 0)


def test_missing_response_rows(venue):
    venue["submit"].side_effect = None
    venue["submit"].return_value = [
        {"orderId": i}
        for i in range(1, 8)
    ]

    result = execute()

    assert not result.success
    assert result.ladder.status == "uncertain"
    assert_counts(result, 7, 0, 3, 0)


def test_duplicate_ids(venue):
    venue["submit"].side_effect = None
    venue["submit"].return_value = [
        {"orderId": i}
        for i in range(1, 10)
    ] + [{"orderId": 9}]

    result = execute()

    assert not result.success
    assert result.ladder.status == "uncertain"
    assert_counts(result, 8, 0, 2, 0)


@pytest.mark.parametrize(
    "payload",
    [None, [], {}, {"orders": None}, "invalid"],
)
def test_missing_response(venue, payload):
    venue["submit"].side_effect = None
    venue["submit"].return_value = payload

    result = execute()

    assert not result.success
    assert result.ladder.status == "uncertain"
    assert_counts(result, 0, 0, 10, 0)


def test_malformed_row(venue):
    venue["submit"].side_effect = None
    venue["submit"].return_value = [
        {"orderId": i}
        for i in range(1, 10)
    ] + [None]

    result = execute()

    assert not result.success
    assert_counts(result, 9, 0, 1, 0)


def test_oversized_response(venue):
    venue["submit"].side_effect = None
    venue["submit"].return_value = [
        {"orderId": i}
        for i in range(1, 12)
    ]

    result = execute()

    assert not result.success
    assert result.ladder.status == "uncertain"
    assert_counts(result, 0, 0, 10, 0)


@pytest.mark.parametrize("oid", [0, -1, "invalid", None])
def test_invalid_order_id(venue, oid):
    venue["submit"].side_effect = None
    venue["submit"].return_value = [
        {"orderId": i}
        for i in range(1, 10)
    ] + [{"orderId": oid}]

    result = execute()

    assert not result.success
    assert_counts(result, 9, 0, 1, 0)


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("timeout"),
        ConnectionError("connection lost"),
        RuntimeError("HTTP 502"),
        RuntimeError("HTTP 503"),
        RuntimeError("HTTP 429"),
        RuntimeError("invalid JSON"),
    ],
)
def test_submission_exception(venue, error):
    venue["submit"].side_effect = error

    result = execute()

    assert not result.success
    assert result.error.code == "LADDER_SUBMISSION_UNCERTAIN"
    assert result.ladder.status == "uncertain"
    assert result.ladder.batch_count == 1
    assert_counts(result, 0, 0, 10, 0)

    assert venue["submit"].call_count == 1
    assert venue["fetch"].call_count == 0


def test_payload_failure(venue):
    venue["build"].side_effect = ValueError("signing failed")

    result = execute()

    assert not result.success
    assert result.error.code == "LADDER_PAYLOAD_FAILED"
    assert result.ladder.batch_count == 0
    assert_counts(result, 0, 0, 0, 10)

    venue["submit"].assert_not_called()


def test_invalid_math_never_submits(venue):
    result = execute(total_volume="0.001")

    assert not result.success
    venue["build"].assert_not_called()
    venue["submit"].assert_not_called()


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_write_transport_never_retries(monkeypatch, method):
    opener = Mock(
        side_effect=urllib.error.URLError("connection lost")
    )

    monkeypatch.setattr(agent.urllib.request, "urlopen", opener)
    monkeypatch.setattr(agent.time, "sleep", Mock())

    with pytest.raises(RuntimeError):
        agent._request_json(
            method,
            "https://example.invalid/test",
            headers={},
            body={"synthetic": True},
        )

    assert opener.call_count == 1


def test_read_transport_preserves_retries(monkeypatch):
    opener = Mock(
        side_effect=urllib.error.URLError("connection lost")
    )

    monkeypatch.setattr(agent.urllib.request, "urlopen", opener)
    monkeypatch.setattr(agent.time, "sleep", Mock())

    with pytest.raises(RuntimeError):
        agent._request_json(
            "GET",
            "https://example.invalid/test",
            headers={},
        )

    assert opener.call_count == agent.MAX_RETRIES + 1


def test_open_order_fallback(venue):
    venue["fetch"].side_effect = None
    venue["fetch"].return_value = None

    venue["open"].side_effect = lambda creds: list(
        venue["orders"].values()
    )

    result = execute()

    assert result.success
    assert result.ladder.verified
    assert venue["open"].call_count == 1
    venue["history"].assert_not_called()
    venue["submit"].assert_called_once()


def test_delayed_open_order_visibility(venue):
    venue["fetch"].side_effect = None
    venue["fetch"].return_value = None

    def delayed(creds):
        if venue["open"].call_count < 3:
            return []
        return list(venue["orders"].values())

    venue["open"].side_effect = delayed

    result = execute()

    assert result.success
    assert result.ladder.verified
    assert venue["open"].call_count == 3
    assert venue["sleep"].call_count == 2
    venue["submit"].assert_called_once()


def test_recent_history_fallback(venue):
    venue["fetch"].side_effect = None
    venue["fetch"].return_value = None

    venue["history"].side_effect = lambda *args, **kwargs: list(
        venue["orders"].values()
    )

    result = execute()

    assert result.success
    assert result.ladder.verified
    assert venue["open"].call_count == 4
    venue["history"].assert_called_once()
    venue["submit"].assert_called_once()


def test_unrelated_identical_orders_not_verified(venue):
    venue["fetch"].side_effect = None
    venue["fetch"].return_value = None

    def unrelated(*args, **kwargs):
        return [
            {**row, "orderId": oid + 10000}
            for oid, row in venue["orders"].items()
        ]

    venue["open"].side_effect = unrelated
    venue["history"].side_effect = unrelated

    result = execute()

    assert result.success
    assert result.ladder.status == "submitted"
    assert not result.ladder.verified
    assert_counts(result, 10, 0, 0, 0)


def test_duplicate_snapshot_rows_not_double_counted(venue):
    venue["fetch"].side_effect = None
    venue["fetch"].return_value = None

    venue["open"].side_effect = lambda creds: [
        venue["orders"][1]
    ] * 10

    result = execute()

    assert result.success
    assert not result.ladder.verified


def test_same_price_different_ids_not_double_counted(venue):
    venue["fetch"].side_effect = None
    venue["fetch"].return_value = None

    def duplicate_prices(creds):
        first = venue["orders"][1]
        return [
            {**first, "orderId": oid}
            for oid in venue["orders"]
        ]

    venue["open"].side_effect = duplicate_prices

    result = execute()

    assert result.success
    assert not result.ladder.verified


def test_snapshot_exceptions_preserve_acknowledgements(venue):
    venue["fetch"].side_effect = TimeoutError("direct read")
    venue["open"].side_effect = TimeoutError("open read")
    venue["history"].side_effect = TimeoutError("history read")

    result = execute()

    assert result.success
    assert result.ladder.status == "submitted"
    assert not result.ladder.verified
    assert_counts(result, 10, 0, 0, 0)
    venue["submit"].assert_called_once()


def test_large_batch_bounded_polling(venue):
    venue["fetch"].side_effect = None
    venue["fetch"].return_value = None

    result = execute(count=200)

    assert result.success
    assert result.ladder.status == "submitted"
    assert venue["fetch"].call_count == 200
    assert venue["open"].call_count == 4
    assert venue["history"].call_count == 1
    assert venue["sleep"].call_count == 3
    venue["submit"].assert_called_once()


def test_mixed_verification_sources(venue):
    venue["fetch"].side_effect = lambda creds, oid: (
        venue["orders"].get(oid) if oid <= 3 else None
    )

    venue["open"].side_effect = lambda creds: [
        venue["orders"][oid] for oid in range(4, 8)
    ]

    venue["history"].side_effect = lambda *args, **kwargs: [
        venue["orders"][oid] for oid in range(8, 11)
    ]

    result = execute()

    assert result.success
    assert result.ladder.verified
    assert_counts(result, 10, 0, 0, 0)


def test_missing_readback_ids_not_verified(venue):
    venue["fetch"].side_effect = None
    venue["fetch"].return_value = None

    def missing_ids(*args, **kwargs):
        return [
            {k: v for k, v in row.items() if k != "orderId"}
            for row in venue["orders"].values()
        ]

    venue["open"].side_effect = missing_ids
    venue["history"].side_effect = missing_ids

    result = execute()

    assert result.success
    assert not result.ladder.verified


def test_acknowledged_count_without_matched_volume(venue):
    venue["fetch"].side_effect = None
    venue["fetch"].return_value = None

    result = execute()

    assert result.success
    assert result.ladder.status == "submitted"
    assert result.ladder.submitted_order_count == 10
    assert result.ladder.accepted_child_count == 10
    assert Decimal(result.ladder.submitted_volume) == 0


def test_partial_matched_volume(venue):
    venue["fetch"].side_effect = lambda creds, oid: (
        venue["orders"].get(oid) if oid <= 3 else None
    )

    result = execute()

    expected = sum(
        Decimal(venue["orders"][oid]["quantity"])
        for oid in range(1, 4)
    )

    assert result.success
    assert result.ladder.status == "submitted"
    assert result.ladder.submitted_order_count == 10
    assert Decimal(result.ladder.submitted_volume) == expected
    assert not result.ladder.verified


def test_partial_acknowledgement_without_readback(venue):
    venue["submit"].side_effect = None
    venue["submit"].return_value = [
        {"orderId": i}
        for i in range(1, 8)
    ] + [{"status": "failed"}] * 3

    venue["fetch"].side_effect = None
    venue["fetch"].return_value = None

    result = execute()

    assert not result.success
    assert result.ladder.status == "partial"
    assert result.ladder.submitted_order_count == 7
    assert result.ladder.accepted_child_count == 7
    assert Decimal(result.ladder.submitted_volume) == 0
    assert_counts(result, 7, 3, 0, 0)


def _valid_confirmed_request():
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    request = {
        "exchange": "hibachi",
        "account": "test",
        "operation": "ladder",
        "symbol": "BTC",
        "side": "buy",
        "distribution": "uniform",
        "order_count": 10,
        "total_volume": "100",
        "start_price": "60000",
        "end_price": "50000",
    }

    request["confirmed_plan"] = (
        prepare_futures_ladder_plan(
            request,
            agent.ladder_constraints(request),
        )
    )

    return request


@pytest.mark.parametrize(
    "change",
    [
        "missing_plan",
        "modified_child",
        "contract_id",
        "account_id",
        "price_increment",
        "size_increment",
    ],
)
def test_confirmed_plan_rejection(venue, change):
    request = _valid_confirmed_request()

    if change == "missing_plan":
        request.pop("confirmed_plan")

    elif change == "modified_child":
        request["confirmed_plan"]["children"][0]["price"] = "999"

    elif change == "contract_id":
        venue["descriptor"]["id"] = 2

    elif change == "account_id":
        venue["credentials"]["account_id"] = "456"

    elif change == "price_increment":
        venue["descriptor"]["tick_size"] = "0.2"

    elif change == "size_increment":
        venue["descriptor"]["step_size"] = "0.002"

    result = agent._ladder("test", request)

    assert not result.success

    expected = (
        "CONFIRMED_LADDER_PLAN_REQUIRED"
        if change == "missing_plan"
        else "CONFIRMED_LADDER_PLAN_CHANGED"
    )

    assert expected in result.error.message

    venue["build"].assert_not_called()
    venue["submit"].assert_not_called()


def test_exact_confirmed_children_without_recalculation(
    venue, monkeypatch
):
    from plugins.trade import ladder_math

    request = _valid_confirmed_request()

    expected = [
        (
            Decimal(child["price"]),
            Decimal(child["size"]),
        )
        for child in request["confirmed_plan"]["children"]
    ]

    def forbidden(*args, **kwargs):
        raise AssertionError(
            "Execution-time ladder recalculation forbidden"
        )

    monkeypatch.setattr(
        ladder_math,
        "compute_futures_ladder",
        forbidden,
    )

    result = agent._ladder("test", request)

    assert result.success

    actual = [
        (child["price"], child["quantity"])
        for child in venue["build"].call_args.kwargs[
            "order_requests"
        ]
    ]

    assert actual == expected
    venue["submit"].assert_called_once()
