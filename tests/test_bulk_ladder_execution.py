"""Offline Bulk ladder execution regression tests."""

from decimal import Decimal as D
from unittest.mock import Mock

import pytest
from confirmed_ladder_helper import confirmed_request

from plugins.trade.agents import x_bulk_agent as bulk


MARKET = {
    "symbol": "BTC",
    "tickSize": "0.1",
    "lotSize": "0.001",
    "minNotional": "0",
}


def request(count=100, distribution="uniform"):
    return {
        "symbol": "BTC",
        "side": "buy",
        "distribution": distribution,
        "order_count": count,
        "total_volume": "10",
        "start_price": "60000",
        "end_price": "50000",
    }



def acknowledged(count, offset=0):
    return {
        "status": "ok",
        "response": {
            "data": {
                "statuses": [
                    {"resting": {"oid": f"order-{offset + i}"}}
                    for i in range(count)
                ]
            }
        },
    }


@pytest.fixture
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("NETWORK ACCESS BLOCKED")

    monkeypatch.setattr("socket.socket.connect", blocked)
    monkeypatch.setattr("socket.socket.connect_ex", blocked)

    monkeypatch.setattr(
        bulk, "_find_market", Mock(return_value=MARKET)
    )

    sequence = iter(range(0, 100000, 1000))
    submit = Mock(
        side_effect=lambda credentials, actions:
            acknowledged(len(actions), next(sequence))
    )
    sleep = Mock()
    live = Mock(return_value={})
    orders = Mock(return_value=[])

    monkeypatch.setattr(bulk, "_submit_order", submit)
    monkeypatch.setattr(bulk.time, "sleep", sleep)
    monkeypatch.setattr(bulk, "_live_account", live)
    monkeypatch.setattr(bulk, "_orders_for", orders)

    monkeypatch.setattr(
        bulk, "_payload_ok",
        lambda payload: payload.get("status") == "ok"
    )
    monkeypatch.setattr(
        bulk, "_bulk_order_ids_from_payload",
        lambda payload: payload.get("ids", [])
    )

    return {
        "submit": submit,
        "sleep": sleep,
        "live": live,
        "orders": orders,
    }


@pytest.mark.parametrize(
    "count,expected",
    [
        (1, [1]),
        (50, [50]),
        (51, [50, 1]),
        (100, [50, 50]),
        (150, [50, 50, 50]),
        (200, [50, 50, 50, 50]),
    ],
)
@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_batch_splitting(
    offline, count, expected, distribution
):
    offline["orders"].return_value = [{}] * count

    result = bulk._ladder(
        {}, "test", confirmed_request(bulk, dict(request(count, distribution), account='test'), bulk._bulk_ladder_constraint_snapshot(MARKET))
    )

    calls = offline["submit"].call_args_list
    batches = [call.args[1] for call in calls]

    assert [len(batch) for batch in batches] == expected
    assert result.data["succeeded"] == count
    assert result.data["failed"] == 0
    assert result.data["batch_count"] == len(expected)

    actions = [
        action["l"]
        for batch in batches
        for action in batch
    ]

    assert all(a["b"] is True for a in actions)
    assert all(a["tif"] == "GTC" for a in actions)
    assert all(a["r"] is False for a in actions)

    total = sum(D(str(a["sz"])) for a in actions)
    assert D("9.99") <= total <= D("10")

    delays = [
        call.args[0]
        for call in offline["sleep"].call_args_list
    ]

    assert delays == [5.0] * (len(expected) - 1) + [1.0]


def test_rate_limit_recovery(offline):
    offline["submit"].side_effect = [
        RuntimeError("HTTP 429"),
        {"status": "ok"},
    ]

    result = bulk._submit_order_with_retries(
        {}, [{"test": 1}],
        max_retries=3,
        base_sleep=5.0,
        label="ladder",
        batch_index=0,
    )

    assert result["status"] == "ok"
    assert offline["submit"].call_count == 2

    calls = offline["submit"].call_args_list
    assert calls[0].args == calls[1].args

    offline["sleep"].assert_called_once_with(5.0)


def test_retry_after_header(offline):
    error = RuntimeError("HTTP 429")
    error.retry_after = "7"

    offline["submit"].side_effect = [
        error,
        {"status": "ok"},
    ]

    bulk._submit_order_with_retries(
        {}, [{"test": 1}],
        max_retries=3,
        base_sleep=5.0,
        label="ladder",
        batch_index=0,
    )

    offline["sleep"].assert_called_once_with(7.0)


def test_rate_limit_exhaustion(offline):
    offline["submit"].side_effect = RuntimeError(
        "HTTP 429"
    )

    with pytest.raises(RuntimeError, match="429"):
        bulk._submit_order_with_retries(
            {}, [{"test": 1}],
            max_retries=3,
            base_sleep=5.0,
            label="ladder",
            batch_index=0,
        )

    assert offline["submit"].call_count == 4

    delays = [
        call.args[0]
        for call in offline["sleep"].call_args_list
    ]

    assert delays == [5.0, 10.0, 20.0]


def test_non_rate_limit_not_retried(offline):
    offline["submit"].side_effect = TimeoutError(
        "submission timed out"
    )

    with pytest.raises(TimeoutError):
        bulk._submit_order_with_retries(
            {}, [{"test": 1}],
            max_retries=3,
            base_sleep=5.0,
            label="ladder",
            batch_index=0,
        )

    assert offline["submit"].call_count == 1
    offline["sleep"].assert_not_called()


def test_partial_batch_failure(offline):
    offline["submit"].side_effect = [
        acknowledged(50),
        {
            "status": "ok",
            "statuses": [{"error": "rejected"}] * 50,
        },
        {
            "status": "ok",
            "statuses": [
                {"resting": {"orderId": 987654000 + i}}
                for i in range(50)
            ],
        },
    ]

    offline["orders"].return_value = [{}] * 50

    result = bulk._ladder({}, "test", confirmed_request(bulk, dict(request(150), account='test'), bulk._bulk_ladder_constraint_snapshot(MARKET)))

    assert offline["submit"].call_count == 3
    assert result.data["succeeded"] == 100
    assert result.data["failed"] == 50
    assert result.data["batch_count"] == 3
    assert result.ladder.rejected_child_count == 50
    assert result.ladder.not_attempted_child_count == 0


def test_partial_rate_limit(offline):
    offline["submit"].side_effect = [
        acknowledged(50),
        RuntimeError("HTTP 429"),
        RuntimeError("HTTP 429"),
        RuntimeError("HTTP 429"),
        RuntimeError("HTTP 429"),
    ]

    offline["orders"].return_value = [{}] * 50

    result = bulk._ladder({}, "test", confirmed_request(bulk, dict(request(150), account='test'), bulk._bulk_ladder_constraint_snapshot(MARKET)))

    assert offline["submit"].call_count == 5
    assert result.data["succeeded"] == 50
    assert result.data["failed"] == 100
    assert result.data["rate_limited"] is True

    calls = offline["submit"].call_args_list
    assert all(
        call.args == calls[1].args
        for call in calls[1:]
    )


def test_first_batch_rate_limit(offline):
    offline["submit"].side_effect = RuntimeError(
        "HTTP 429"
    )

    result = bulk._ladder({}, "test", confirmed_request(bulk, dict(request(100), account='test'), bulk._bulk_ladder_constraint_snapshot(MARKET)))

    assert offline["submit"].call_count == 4
    assert result.data["succeeded"] == 0
    assert result.data["rate_limited"] is True
    offline["live"].assert_not_called()


def test_ambiguous_submission_continues(
    offline, monkeypatch
):
    offline["submit"].side_effect = [
        acknowledged(50),
        TimeoutError("submission timed out"),
        {
            "status": "ok",
            "statuses": [
                {"resting": {"orderId": 987654000 + i}}
                for i in range(50)
            ],
        },
    ]

    original = bulk._non_retry_safe_ladder_failure
    handler = Mock(wraps=original)

    monkeypatch.setattr(
        bulk, "_non_retry_safe_ladder_failure", handler
    )

    result = bulk._ladder({}, "test", confirmed_request(bulk, dict(request(150), account='test'), bulk._bulk_ladder_constraint_snapshot(MARKET)))

    assert offline["submit"].call_count == 3
    handler.assert_called_once()

    details = handler.call_args.kwargs

    assert details["accepted_count"] == 100
    assert details["requested_count"] == 150
    assert len(details["accepted_order_ids"]) == 100
    assert details["batches"][1]["status_unknown"]

    assert result.ladder.accepted_child_count == 100
    assert result.ladder.uncertain_child_count == 50
    assert result.ladder.not_attempted_child_count == 0

    offline["live"].assert_called_once()


def test_verification_failure_does_not_resubmit(offline):
    offline["live"].side_effect = RuntimeError(
        "verification unavailable"
    )

    result = bulk._ladder({}, "test", confirmed_request(bulk, dict(request(100), account='test'), bulk._bulk_ladder_constraint_snapshot(MARKET)))

    assert offline["submit"].call_count == 2
    assert result.data["succeeded"] == 100
    assert result.data["verification_delayed"] is True
    assert "verification_error" in result.data


def test_invalid_math_never_submits(offline):
    req = request(100)
    req["total_volume"] = "0.001"

    bulk._ladder({}, "test", req)

    offline["submit"].assert_not_called()
    offline["live"].assert_not_called()


def test_mixed_child_acknowledgements(offline):
    payload = acknowledged(10)
    statuses = payload["response"]["data"]["statuses"]

    statuses[2] = {"error": "rejected"}
    statuses[7] = {"error": "rejected"}

    offline["submit"].side_effect = None
    offline["submit"].return_value = payload

    req = confirmed_request(
        bulk,
        dict(request(10, "half_gaussian"), account="test"),
        bulk._bulk_ladder_constraint_snapshot(MARKET),
    )

    result = bulk._ladder({}, "test", req)

    assert result.ladder.accepted_child_count == 8
    assert result.ladder.submitted_order_count == 8
    assert result.ladder.verified is False

    actions = offline["submit"].call_args.args[1]

    expected = sum(
        D(str(action["l"]["sz"]))
        for index, action in enumerate(actions)
        if index not in {2, 7}
    )

    assert D(result.ladder.submitted_volume) == expected
    offline["submit"].assert_called_once()


def test_generic_batch_ok_is_not_child_acceptance(offline):
    offline["submit"].side_effect = None
    offline["submit"].return_value = {"status": "ok"}

    req = confirmed_request(
        bulk,
        dict(request(100), account="test"),
        bulk._bulk_ladder_constraint_snapshot(MARKET),
    )

    result = bulk._ladder({}, "test", req)

    assert result.data["status_unknown"] is True
    assert result.data["retry_safe"] is False
    assert result.data["accepted_child_count"] == 0
    assert offline["submit"].call_count == 2
    assert result.ladder.uncertain_child_count == 100
    assert result.ladder.not_attempted_child_count == 0


def test_incomplete_child_acknowledgements():
    accepted, rejected, uncertain, ids = (
        bulk._bulk_ladder_acknowledgements(
            acknowledged(3), 10
        )
    )

    assert accepted == []
    assert rejected == []
    assert uncertain == list(range(10))
    assert ids == []


def test_duplicate_child_ids_are_uncertain():
    payload = acknowledged(2)
    statuses = payload["response"]["data"]["statuses"]
    statuses[1] = statuses[0]

    accepted, rejected, uncertain, ids = (
        bulk._bulk_ladder_acknowledgements(payload, 2)
    )

    assert accepted == [0]
    assert rejected == []
    assert uncertain == [1]
    assert len(ids) == 1
