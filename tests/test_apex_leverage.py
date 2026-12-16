from copy import deepcopy
from decimal import Decimal
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_apex_agent as ap


SYMBOL = "BTC-USDT"

CREDS = {
    "account": "test",
    "account_id": "123",
    "api_key": "test-key",
    "api_secret": "test-secret",
    "passphrase": "test-passphrase",
}


def market():
    return {
        "symbol": SYMBOL,
        "displayMinLeverage": 1,
        "displayMaxLeverage": 100,
        "initialMarginRate": "0.01000",
        "defaultInitialMarginRate": "0.05",
    }


def snapshot(rate="0.01000"):
    return {
        "id": "123",
        "contractAccount": {
            "minInitialMarginRate": "0",
        },
        "positions": [
            {
                "symbol": SYMBOL,
                "side": side,
                "size": "0",
                "customInitialMarginRate": rate,
            }
            for side in ("LONG", "SHORT")
        ],
    }


@pytest.fixture
def client(monkeypatch):
    c = Mock()

    c.configV3 = {
        "contractConfig": {
            "perpetualContract": [market()],
            "stockContract": [],
            "prelaunchContract": [],
        }
    }

    c.get_account_v3.return_value = snapshot()

    monkeypatch.setattr(
        ap, "_lookup_credentials",
        lambda account: deepcopy(CREDS),
    )

    monkeypatch.setattr(
        ap, "_apex_leverage_client",
        lambda credentials: c,
    )

    monkeypatch.setattr("time.sleep", lambda _: None)

    return c


def request(target=20, **overrides):
    result = {
        "operation": "set_leverage",
        "account": "test",
        "symbol": SYMBOL,
        "leverage": target,
        "expected_current": 100,
        "expected_margin_mode": "unspecified",
        "confirmed": True,
        "dry_run": False,
    }

    result.update(overrides)

    return result


def test_read_at_maximum(client):
    response = ap.execute({
        "operation": "get_leverage",
        "account": "test",
        "symbol": SYMBOL,
    })

    assert response.success
    assert response.data["leverage"] == {
        "symbol": SYMBOL,
        "current": 100,
        "maximum": 100,
        "margin_mode": "unspecified",
    }

    client.set_initial_margin_rate_v3.assert_not_called()


@pytest.mark.parametrize(
    "target,rate",
    [
        (1, "1"),
        (2, "0.5"),
        (5, "0.2"),
        (10, "0.1"),
        (20, "0.05"),
        (25, "0.04"),
        (50, "0.02"),
    ],
)
def test_reduce_leverage(client, target, rate):
    client.get_account_v3.side_effect = [
        snapshot(),
        snapshot(rate),
    ]

    response = ap.execute(request(target))

    assert response.success
    assert response.data["verified"] is True
    assert response.data["leverage"]["current"] == target

    client.set_initial_margin_rate_v3.assert_called_once_with(
        symbol=SYMBOL,
        initialMarginRate=rate,
    )


def test_increase_to_maximum(client):
    client.get_account_v3.side_effect = [
        snapshot("0.05"),
        snapshot("0.01"),
    ]

    response = ap.execute(
        request(100, expected_current=20)
    )

    assert response.success
    assert response.data["verified"] is True

    client.set_initial_margin_rate_v3.assert_called_once_with(
        symbol=SYMBOL,
        initialMarginRate="0.01",
    )


def test_unchanged(client):
    response = ap.execute(request(100))

    assert response.success
    assert response.data["unchanged"] is True

    client.set_initial_margin_rate_v3.assert_not_called()


@pytest.mark.parametrize(
    "target",
    [0, -1, 101, True, 1.5, 3, 30, 60, None],
)
def test_invalid_target(client, target):
    response = ap.execute(request(target))

    assert not response.success
    client.set_initial_margin_rate_v3.assert_not_called()


@pytest.mark.parametrize(
    "overrides",
    [
        {"confirmed": False},
        {"confirmed": 1},
        {"dry_run": True},
        {"dry_run": None},
        {"dry_run": 0},
        {"expected_current": 20},
        {"expected_current": True},
        {"expected_margin_mode": "cross"},
        {"symbol": "UNKNOWN-USDT"},
    ],
)
def test_invalid_confirmation(client, overrides):
    response = ap.execute(request(**overrides))

    assert not response.success
    client.set_initial_margin_rate_v3.assert_not_called()


@pytest.mark.parametrize(
    "problem",
    [
        "wrong_account",
        "missing_account",
        "missing_position",
        "duplicate_position",
        "different_side_rates",
        "zero_rate",
        "negative_rate",
        "nonfinite_rate",
        "duplicate_market",
        "rwa_collision",
    ],
)
def test_ambiguous_metadata(client, problem):
    state = snapshot()

    contracts = client.configV3["contractConfig"]

    if problem == "wrong_account":
        state["id"] = "456"

    elif problem == "missing_account":
        state.pop("id")

    elif problem == "missing_position":
        state["positions"].pop()

    elif problem == "duplicate_position":
        state["positions"].append(
            deepcopy(state["positions"][0])
        )

    elif problem == "different_side_rates":
        state["positions"][0]["customInitialMarginRate"] = "0.05"

    elif problem in {
        "zero_rate", "negative_rate", "nonfinite_rate"
    }:
        rate = {
            "zero_rate": "0",
            "negative_rate": "-0.01",
            "nonfinite_rate": "NaN",
        }[problem]

        state = snapshot(rate)

    elif problem == "duplicate_market":
        contracts["perpetualContract"].append(market())

    elif problem == "rwa_collision":
        contracts["stockContract"].append(market())

    client.get_account_v3.return_value = state

    response = ap.execute(request())

    assert not response.success
    client.set_initial_margin_rate_v3.assert_not_called()


def test_account_margin_floor(client):
    state = snapshot("0.05")

    state["contractAccount"]["minInitialMarginRate"] = "0.05"

    client.get_account_v3.return_value = state

    response = ap.execute(
        request(50, expected_current=20)
    )

    assert not response.success
    client.set_initial_margin_rate_v3.assert_not_called()


def test_unverified_submission(client):
    response = ap.execute(request())

    assert not response.success

    client.set_initial_margin_rate_v3.assert_called_once()

    assert client.get_account_v3.call_count == 5


def test_ambiguous_submission_no_retry(client):
    client.set_initial_margin_rate_v3.side_effect = TimeoutError

    response = ap.execute(request())

    assert not response.success
    client.set_initial_margin_rate_v3.assert_called_once()


def test_timeout_but_readback_verified(client):
    client.set_initial_margin_rate_v3.side_effect = TimeoutError

    client.get_account_v3.side_effect = [
        snapshot(),
        snapshot("0.05"),
    ]

    response = ap.execute(request())

    assert response.success
    assert response.data["verified"] is True

    client.set_initial_margin_rate_v3.assert_called_once()


def test_primary_client_constructor(monkeypatch):
    from apexomni import http_private_sign as sdk

    constructor = Mock()

    monkeypatch.setattr(
        sdk, "HttpPrivateRwa_v3", constructor
    )

    result = ap._apex_leverage_client(CREDS)

    assert result is constructor.return_value

    kwargs = constructor.call_args.kwargs

    assert kwargs["default_to_rwa"] is False
    assert kwargs["force_retry"] is False
    assert kwargs["max_retries"] == 1

    result.set_default_account_type.assert_called_once_with(
        "primary"
    )
