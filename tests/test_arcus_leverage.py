import json
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_arcus_agent as arcus
from plugins.trade.leverage import LeverageInfo


@pytest.fixture
def credentials():
    secret = "11" * 32

    return {
        "account": "test",
        "wallet": "0x" + "1" * 40,
        "account_index": 3,
        "private_key_hex": secret,
        "api_signing_key":
            arcus._ed25519_public_key_from_hex(secret),
        "base_url": "https://api.arcus.xyz",
    }


@pytest.fixture
def request_data():
    return {
        "operation": "set_leverage",
        "account": "test",
        "symbol": "BTC-USD",
        "leverage": 20,
        "expected_current": 40,
        "expected_margin_mode": "cross",
        "confirmed": True,
        "dry_run": False,
    }


def info(current=40, mode="cross"):
    return LeverageInfo("BTC-USD", current, 40, mode)


def ack(credentials, target=20, status="APPLIED"):
    return {
        "address": credentials["wallet"],
        "accountIndex": credentials["account_index"],
        "marketId": 1,
        "leverage": target,
        "status": status,
    }


def mock_state(monkeypatch, credentials, states):
    monkeypatch.setattr(
        arcus,
        "_arcus_leverage_credentials",
        Mock(return_value=credentials),
    )

    monkeypatch.setattr(
        arcus,
        "_arcus_read_leverage",
        Mock(side_effect=states),
    )

    monkeypatch.setattr("time.sleep", lambda _: None)


def test_capabilities():
    assert "get_leverage" in arcus.capabilities()
    assert "set_leverage" in arcus.capabilities()


@pytest.mark.parametrize("current", [1, 10, 20, 40])
@pytest.mark.parametrize("mode", ["CROSS", "ISOLATED"])
def test_fresh_read(
    monkeypatch, credentials, current, mode
):
    markets = {
        "markets": [{
            "marketId": 1,
            "marketDisplayName": "BTC-USD",
            "initialMarginFraction": "0.025",
        }]
    }

    snapshot = {
        "address": credentials["wallet"],
        "accountIndex": 3,
        "leverages": [{
            "marketId": 1,
            "marketDisplayName": "BTC-USD",
            "leverage": current,
            "marginMode": mode,
            "isolated": mode == "ISOLATED",
        }],
    }

    def get(creds, path, **kwargs):
        assert kwargs == {
            "use_cache": False,
            "allow_stale_on_backoff": False,
            "force_refresh": True,
        }

        return {
            "/v1/markets": markets,
            "/v1/leverages": snapshot,
        }[path]

    monkeypatch.setattr(arcus, "_public_get", get)

    actual, market_id = arcus._arcus_read_leverage(
        credentials, "BTC-USD"
    )

    assert actual == info(current, mode.lower())
    assert market_id == 1


@pytest.mark.parametrize("field,value", [
    ("address", "0x" + "9" * 40),
    ("accountIndex", 0),
    ("accountIndex", True),
    ("accountIndex", "3"),
])
def test_account_identity(credentials, field, value):
    response = ack(credentials)
    response[field] = value

    with pytest.raises(ValueError):
        arcus._arcus_leverage_identity(
            credentials, response
        )


@pytest.mark.parametrize("overrides", [
    {"confirmed": False},
    {"confirmed": "true"},
    {"dry_run": True},
    {"dry_run": None},
    {"expected_current": 25},
    {"expected_current": True},
    {"expected_margin_mode": "isolated"},
    {"leverage": 41},
    {"leverage": 0},
    {"leverage": -1},
    {"leverage": True},
    {"leverage": 1.5},
])
def test_invalid_requests(
    monkeypatch, credentials, request_data, overrides
):
    mock_state(monkeypatch, credentials, [(info(), 1)])

    submit = Mock()

    monkeypatch.setattr(
        arcus, "_arcus_submit_leverage", submit
    )

    result = arcus.execute({
        **request_data, **overrides
    })

    assert not result.success
    submit.assert_not_called()


@pytest.mark.parametrize("current,target", [
    (40, 20),
    (20, 40),
    (40, 1),
    (1, 40),
])
@pytest.mark.parametrize("http,status", [
    (200, "APPLIED"),
    (202, "ACK"),
])
def test_confirmed_change(
    monkeypatch, credentials, request_data,
    current, target, http, status
):
    mock_state(
        monkeypatch, credentials,
        [(info(current), 1), (info(target), 1)],
    )

    submit = Mock(
        return_value=(
            http, ack(credentials, target, status)
        )
    )

    monkeypatch.setattr(
        arcus, "_arcus_submit_leverage", submit
    )

    result = arcus.execute({
        **request_data,
        "expected_current": current,
        "leverage": target,
    })

    assert result.success
    assert result.data["verified"] is True
    assert result.data["leverage"]["current"] == target

    submit.assert_called_once_with(
        credentials, 1, target
    )


def test_noop(
    monkeypatch, credentials, request_data
):
    mock_state(monkeypatch, credentials, [(info(), 1)])

    submit = Mock()

    monkeypatch.setattr(
        arcus, "_arcus_submit_leverage", submit
    )

    result = arcus.execute({
        **request_data, "leverage": 40
    })

    assert result.success
    assert result.data["changed"] is False
    submit.assert_not_called()


@pytest.mark.parametrize("status", [400, 401, 403, 422, 429])
def test_rejection(
    monkeypatch, credentials, request_data, status
):
    mock_state(monkeypatch, credentials, [(info(), 1)])

    submit = Mock(return_value=(
        status, {"status": "REJECTED"}
    ))

    monkeypatch.setattr(
        arcus, "_arcus_submit_leverage", submit
    )

    result = arcus.execute(request_data)

    assert not result.success
    assert submit.call_count == 1


@pytest.mark.parametrize("visible", [False, True])
def test_timeout_never_retried(
    monkeypatch, credentials, request_data, visible
):
    actual = info(20 if visible else 40)

    mock_state(
        monkeypatch, credentials,
        [(info(), 1)] + [(actual, 1)] * 4,
    )

    submit = Mock(side_effect=TimeoutError())

    monkeypatch.setattr(
        arcus, "_arcus_submit_leverage", submit
    )

    result = arcus.execute(request_data)

    assert not result.success
    assert submit.call_count == 1


def test_wrong_margin_mode_not_verified(
    monkeypatch, credentials, request_data
):
    mock_state(
        monkeypatch, credentials,
        [(info(), 1)] + [(info(20, "isolated"), 1)] * 4,
    )

    submit = Mock(
        return_value=(200, ack(credentials))
    )

    monkeypatch.setattr(
        arcus, "_arcus_submit_leverage", submit
    )

    result = arcus.execute(request_data)

    assert not result.success
    assert submit.call_count == 1


def test_scheme_two_signature(monkeypatch, credentials):
    sequence = []

    def gate():
        sequence.append("gate")
        return 0

    def timestamp():
        sequence.append("timestamp")
        return 1234567890000000000

    monkeypatch.setattr(
        arcus._ARCUS_WRITE_GATE, "wait_for_slot", gate
    )

    monkeypatch.setattr("time.time_ns", timestamp)

    response = Mock(status_code=200)
    response.json.return_value = ack(credentials)

    post = Mock(return_value=response)

    monkeypatch.setattr(arcus.requests, "post", post)

    status, result = arcus._arcus_submit_leverage(
        credentials, 1, 20
    )

    assert status == 200
    assert sequence == ["gate", "timestamp"]

    post.assert_called_once()

    args, kwargs = post.call_args

    assert args[0] == (
        "https://api.arcus.xyz/v1/setLeverage"
    )

    payload = json.loads(kwargs["data"])

    assert payload == {
        "address": credentials["wallet"],
        "accountIndex": 3,
        "marketId": 1,
        "leverage": 20,
    }

    assert kwargs["allow_redirects"] is False

    headers = kwargs["headers"]

    message = (
        headers["X-Timestamp"]
        + "setLeverage"
        + kwargs["data"]
    ).encode()

    key = arcus._ed25519_private_key_from_hex(
        credentials["private_key_hex"]
    )

    key.public_key().verify(
        bytes.fromhex(headers["X-Signature"]),
        message,
    )
