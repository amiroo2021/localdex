"""Offline execution regression tests for EdgeX ladders."""

import asyncio
from decimal import Decimal as D
from unittest.mock import Mock, AsyncMock

import pytest

from plugins.trade.agents import x_edgex_agent as edge


def request(count=50, distribution="uniform", side="buy"):
    return {
        "account": "test",
        "symbol": "BTC",
        "side": side,
        "distribution": distribution,
        "order_count": count,
        "total_volume": "10",
        "start_price": "60000" if side == "buy" else "50000",
        "end_price": "50000" if side == "buy" else "60000",
    }


@pytest.fixture
def offline(monkeypatch):
    import socket

    def blocked(*args, **kwargs):
        raise AssertionError("External network access prohibited")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)

    creds = {
        "account": "test",
        "account_id": "123",
        "signer_key": "synthetic-test-key",
    }

    monkeypatch.setattr(
        edge, "_credentials", Mock(return_value=creds)
    )

    monkeypatch.setattr(
        edge, "_resolve_contract",
        Mock(return_value=("1001", "BTC"))
    )

    monkeypatch.setattr(
        edge, "_contract_rules",
        Mock(return_value=(
            D("0.1"), D("0.001"), D("0.001")
        ))
    )

    active = Mock(return_value=[])
    monkeypatch.setattr(edge, "_active_orders", active)

    client = Mock()
    client.close = AsyncMock()

    counter = iter(range(1, 1000))

    async def submit(**kwargs):
        return {"id": str(next(counter))}

    client.create_limit_order = AsyncMock(
        side_effect=submit
    )

    build = Mock(return_value=client)
    monkeypatch.setattr(edge, "_build_client", build)

    monkeypatch.setattr(edge, "_run_async", asyncio.run)

    sleep = AsyncMock()
    monkeypatch.setattr(edge.asyncio, "sleep", sleep)

    monkeypatch.setattr(
        edge, "_edgex_extract_order_id",
        lambda raw: raw.get("id") if isinstance(raw, dict) else None
    )

    verify = Mock(return_value=(True, []))
    monkeypatch.setattr(
        edge, "_verify_ladder_submission", verify
    )

    return client, build, active, verify, sleep


def assert_counts(result, accepted, uncertain,
                  rejected, not_attempted):
    ladder = result.ladder

    assert ladder.accepted_child_count == accepted
    assert ladder.uncertain_child_count == uncertain
    assert ladder.rejected_child_count == rejected
    assert ladder.not_attempted_child_count == not_attempted

    assert (
        accepted + uncertain + rejected + not_attempted
        == ladder.requested_order_count
    )


@pytest.mark.parametrize("count", [1, 25, 26, 50, 100, 200])
@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"]
)
def test_successful_execution(offline, count, distribution):
    client, build, active, verify, sleep = offline

    result = edge._ladder(_confirmed_edgex_request(request(count, distribution)))

    assert result.ladder.status == "success"
    assert result.ladder.verified is True

    assert_counts(result, count, 0, 0, 0)

    assert client.create_limit_order.await_count == count
    assert build.call_count == 1
    assert client.close.await_count == 1
    assert verify.call_count == 1

    assert result.ladder.batch_count == (count + 24) // 25

    delays = [c.args[0] for c in sleep.await_args_list]

    expected = [
        1.0 if i % 25 == 0 else 0.08
        for i in range(1, count)
    ]

    assert delays == expected

    submitted = [
        c.kwargs
        for c in client.create_limit_order.await_args_list
    ]

    assert all(c["contract_id"] == "1001" for c in submitted)

    assert all(
        c["side"] == edge.OrderSide.BUY
        for c in submitted
    )

    assert sum(D(c["size"]) for c in submitted) <= D("10")


def test_sell_execution(offline):
    client, build, active, verify, sleep = offline

    result = edge._ladder(_confirmed_edgex_request(request(50, side="sell")))

    assert result.ladder.verified is True

    assert all(
        c.kwargs["side"] == edge.OrderSide.SELL
        for c in client.create_limit_order.await_args_list
    )


def test_preflight_failure_blocks_submission(offline):
    client, build, active, verify, sleep = offline

    active.side_effect = RuntimeError(
        "Active orders unavailable"
    )

    result = edge._ladder(request())

    assert result.ladder is None
    assert build.call_count == 0
    assert client.create_limit_order.await_count == 0


def test_invalid_preflight_response(offline):
    client, build, active, verify, sleep = offline

    active.return_value = None

    result = edge._ladder(request())

    assert result.ladder is None
    assert build.call_count == 0


def test_account_cap_blocks_submission(offline):
    client, build, active, verify, sleep = offline

    active.return_value = [
        {"id": str(i)} for i in range(175)
    ]

    result = edge._ladder(request(26))

    assert result.ladder is None
    assert build.call_count == 0
    assert client.create_limit_order.await_count == 0


def test_exact_remaining_capacity(offline):
    client, build, active, verify, sleep = offline

    active.return_value = [
        {"id": str(i)} for i in range(175)
    ]

    result = edge._ladder(_confirmed_edgex_request(request(25)))

    assert result.ladder.verified is True
    assert client.create_limit_order.await_count == 25


@pytest.mark.parametrize("count", [10, 50, 100, 200])
def test_verification_incomplete(offline, count):
    client, build, active, verify, sleep = offline

    verify.return_value = (False, [])

    result = edge._ladder(_confirmed_edgex_request(request(count)))

    assert result.ladder.status == "submitted"
    assert result.ladder.verified is False
    assert result.ladder.partial is False

    assert_counts(result, count, 0, 0, 0)

    assert result.data["verification_delayed"] is True
    assert result.data["retry_safe"] is False


def test_verification_exception(offline):
    client, build, active, verify, sleep = offline

    verify.side_effect = RuntimeError(
        "Verification unavailable"
    )

    result = edge._ladder(_confirmed_edgex_request(request(100)))

    assert result.ladder.status == "submitted"
    assert result.ladder.verified is False
    assert_counts(result, 100, 0, 0, 0)


def test_rate_limit_recovery(offline):
    client, build, active, verify, sleep = offline

    client.create_limit_order.side_effect = [
        RuntimeError("HTTP 429"),
        {"id": "1"},
    ]

    result = edge._ladder(_confirmed_edgex_request(request(1)))

    assert result.ladder.status == "success"
    assert client.create_limit_order.await_count == 2

    calls = client.create_limit_order.await_args_list
    assert calls[0].kwargs == calls[1].kwargs

    assert [c.args[0] for c in sleep.await_args_list] == [3.0]


def test_rate_limit_exhaustion(offline):
    client, build, active, verify, sleep = offline

    client.create_limit_order.side_effect = RuntimeError(
        "HTTP 429"
    )

    result = edge._ladder(_confirmed_edgex_request(request(50)))

    assert result.ladder.status == "rate_limited"
    assert result.ladder.rate_limited is True

    assert_counts(result, 0, 0, 1, 49)

    assert client.create_limit_order.await_count == 4

    assert [
        c.args[0] for c in sleep.await_args_list
    ] == [3.0, 6.0, 9.0]

    assert verify.call_count == 0


def test_partial_rate_limit(offline):
    client, build, active, verify, sleep = offline

    client.create_limit_order.side_effect = [
        {"id": "1"},
        {"id": "2"},
        *[RuntimeError("HTTP 429") for _ in range(4)]
    ]

    result = edge._ladder(_confirmed_edgex_request(request(50)))

    assert result.ladder.status == "partial"
    assert result.ladder.rate_limited is True

    assert_counts(result, 2, 0, 1, 47)

    assert client.create_limit_order.await_count == 6
    assert verify.call_count == 0


@pytest.mark.parametrize("error", [
    TimeoutError("Request timed out"),
    ConnectionError("Connection reset"),
    RuntimeError("HTTP 502"),
    RuntimeError("HTTP 503"),
    RuntimeError("HTTP 504"),
    RuntimeError("Unknown SDK error"),
    TimeoutError("Timeout after HTTP 429"),
])
def test_ambiguous_submission_not_retried(offline, error):
    client, build, active, verify, sleep = offline

    client.create_limit_order.side_effect = [
        {"id": "1"},
        error,
    ] + [
        {"id": str(i)}
        for i in range(3, 51)
    ]

    result = edge._ladder(_confirmed_edgex_request(request(50)))

    assert result.ladder.status == "uncertain"
    assert result.ladder.verified is False

    assert_counts(result, 49, 1, 0, 0)

    assert client.create_limit_order.await_count == 50
    assert result.ladder.child_order_ids == (
        ["1"] + [str(i) for i in range(3, 51)]
    )
    assert verify.call_count == 0


@pytest.mark.parametrize("response", [
    None,
    {},
    {"id": ""},
    {"id": "1"},
    "invalid response",
])
def test_missing_or_duplicate_order_id(offline, response):
    client, build, active, verify, sleep = offline

    client.create_limit_order.side_effect = [
        {"id": "1"},
        response,
    ] + [
        {"id": str(i)}
        for i in range(3, 51)
    ]

    result = edge._ladder(_confirmed_edgex_request(request(50)))

    assert result.ladder.status == "uncertain"

    assert_counts(result, 49, 1, 0, 0)

    assert result.ladder.child_order_ids == (
        ["1"] + [str(i) for i in range(3, 51)]
    )
    assert client.create_limit_order.await_count == 50


def test_first_child_uncertain(offline):
    client, build, active, verify, sleep = offline

    client.create_limit_order.side_effect = TimeoutError(
        "Request timed out"
    )

    result = edge._ladder(_confirmed_edgex_request(request(50)))

    assert result.ladder.status == "uncertain"
    assert_counts(result, 0, 50, 0, 0)

    assert client.create_limit_order.await_count == 50


def test_client_close_failure_preserves_result(offline):
    client, build, active, verify, sleep = offline

    client.close.side_effect = RuntimeError("Close failed")

    result = edge._ladder(_confirmed_edgex_request(request(50)))

    assert result.ladder.status == "success"
    assert_counts(result, 50, 0, 0, 0)


def test_invalid_math_blocks_submission(offline):
    client, build, active, verify, sleep = offline

    req = request(100)
    req["total_volume"] = "0.001"

    result = edge._ladder(req)

    assert result.ladder is None
    assert build.call_count == 0
    assert client.create_limit_order.await_count == 0


def _confirmed_edgex_request(request):
    from plugins.trade.agents import x_edgex_agent as adapter
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    routed = dict(request)
    routed["exchange"] = "edgex"
    routed["operation"] = "ladder"

    snapshot = adapter.ladder_constraints(routed)

    routed["confirmed_plan"] = prepare_futures_ladder_plan(
        routed, snapshot
    )

    return routed
