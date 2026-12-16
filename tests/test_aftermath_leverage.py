import pytest

from plugins.trade.agents import x_aftermath_agent as af


@pytest.fixture
def venue(monkeypatch):
    credentials = {"account": "bitget"}

    state = {
        "current": 20.0,
        "ratio": 0.04,
        "writes": [],
        "record": True,
        "apply": True,
        "duplicate": False,
        "raise_after_submit": False,
    }

    market = {
        "objectId": "market-btc",
        "marketParams": {
            "baseAssetSymbol": "BTCUSD",
        },
    }

    def markets(c):
        market["marketParams"]["marginRatioInitial"] = (
            state["ratio"]
        )

        return (
            [market, dict(market)]
            if state["duplicate"]
            else [market]
        )

    monkeypatch.setattr(af, "_all_markets", markets)

    monkeypatch.setattr(
        af, "_market_symbol", lambda row: "BTC"
    )

    monkeypatch.setattr(
        af, "_market_params",
        lambda row: row["marketParams"],
    )

    monkeypatch.setattr(
        af, "_account_positions",
        lambda c: {
            "positions": [{
                "marketId": "market-btc",
                "leverage": state["current"],
                "baseAssetAmount": 0.0,
            }] if state["record"] else [],
        },
    )

    monkeypatch.setattr(
        af, "_resolve_leverage_cap_id", lambda c: "test-cap"
    )

    monkeypatch.setattr(
        af, "_build_metadata", lambda c: {}
    )

    def submit(c, route, payload):
        assert route == "setLeverage"
        assert payload["chId"] == "market-btc"
        assert payload["accountId"] == "test-cap"

        state["writes"].append(dict(payload))

        if state["apply"]:
            state["current"] = payload["leverage"]

        if state["raise_after_submit"]:
            raise RuntimeError("Uncertain submission")

        return {"executed": True}

    monkeypatch.setattr(
        af, "_sign_and_submit", submit
    )

    monkeypatch.setattr("time.sleep", lambda _: None)

    return credentials, state


def leverage_request(**extra):
    return {
        "symbol": "BTC",
        "leverage": 10,
        "expected_current": 20,
        "expected_margin_mode": "unspecified",
        "confirmed": True,
        "dry_run": False,
        **extra,
    }


@pytest.mark.parametrize("symbol", [
    "BTC", "market-btc",
])
def test_read_zero_position(venue, symbol):
    credentials, state = venue

    info, mid, ch = af._read_instrument_leverage(
        credentials, symbol
    )

    assert info.current == 20
    assert info.maximum == 25
    assert info.margin_mode == "unspecified"
    assert mid == ch == "market-btc"
    assert state["writes"] == []


def test_missing_record(venue):
    credentials, state = venue
    state["record"] = False

    result = af._get_leverage(
        credentials, {"symbol": "BTC"}
    )

    assert not result.success
    assert state["writes"] == []


@pytest.mark.parametrize("target", [1, 10, 25])
def test_verified_change(venue, target):
    credentials, state = venue

    result = af._set_leverage(
        credentials,
        leverage_request(leverage=target),
    )

    assert result.success
    assert result.data["verified"] is True
    assert result.data["leverage"]["current"] == target
    assert len(state["writes"]) == 1


def test_reduce_from_maximum(venue):
    credentials, state = venue
    state["current"] = 25.0

    result = af._set_leverage(
        credentials,
        leverage_request(expected_current=25),
    )

    assert result.success
    assert state["current"] == 10
    assert len(state["writes"]) == 1


@pytest.mark.parametrize("extra", [
    {"confirmed": False},
    {"confirmed": 1},
    {"dry_run": True},
    {"dry_run": "false"},
    {"expected_current": 5},
    {"expected_current": True},
    {"expected_margin_mode": "cross"},
    {"leverage": 26},
    {"leverage": 0},
    {"leverage": 1.5},
    {"symbol": "BT"},
    {"symbol": "0x123"},
])
def test_invalid_request_no_write(venue, extra):
    credentials, state = venue

    result = af._set_leverage(
        credentials, leverage_request(**extra)
    )

    assert not result.success
    assert state["writes"] == []


def test_ambiguous_market_no_write(venue):
    credentials, state = venue
    state["duplicate"] = True

    result = af._set_leverage(
        credentials, leverage_request()
    )

    assert not result.success
    assert state["writes"] == []


def test_noop(venue):
    credentials, state = venue

    result = af._set_leverage(
        credentials,
        leverage_request(leverage=20),
    )

    assert result.success
    assert result.data["changed"] is False
    assert state["writes"] == []


def test_unverified_no_retry(venue):
    credentials, state = venue
    state["apply"] = False

    result = af._set_leverage(
        credentials, leverage_request()
    )

    assert not result.success
    assert len(state["writes"]) == 1


def test_ambiguous_submission_no_retry(venue):
    credentials, state = venue
    state["raise_after_submit"] = True

    result = af._set_leverage(
        credentials, leverage_request()
    )

    assert not result.success
    assert len(state["writes"]) == 1


@pytest.mark.parametrize("value", [
    0, -1, 2.5, "NaN", "Infinity",
])
def test_invalid_exchange_leverage(venue, value):
    credentials, state = venue
    state["current"] = value

    result = af._get_leverage(
        credentials, {"symbol": "BTC"}
    )

    assert not result.success
    assert state["writes"] == []


def test_capabilities():
    assert "get_leverage" in af.capabilities()
    assert "set_leverage" in af.capabilities()


def test_capability_matches_configured_account(monkeypatch):
    correct = "0x" + "a" * 64
    wrong = "0x" + "b" * 64

    credentials = {
        "account_id": "672",
        "address": "test-address",
        "cap_id": wrong,
    }

    monkeypatch.setattr(
        af, "_post_json",
        lambda *args: [
            {
                "type": "capability",
                "accountNumber": "999",
                "id": wrong,
            },
            {
                "type": "capability",
                "accountNumber": "672",
                "id": correct,
            },
            {
                "type": "account",
                "accountNumber": "672",
                "id": wrong,
            },
        ],
    )

    assert af._resolve_leverage_cap_id(credentials) == correct


@pytest.mark.parametrize("records", [
    [],
    [
        {
            "type": "capability",
            "accountNumber": "999",
            "id": "0x" + "a" * 64,
        },
    ],
    [
        {
            "type": "capability",
            "id": "0x" + "a" * 64,
        },
    ],
    [
        {
            "type": "capability",
            "accountNumber": "672",
            "id": "invalid",
        },
    ],
    [
        {
            "type": "capability",
            "accountNumber": "672",
            "id": "0x" + "a" * 64,
        },
        {
            "type": "capability",
            "accountNumber": "672",
            "id": "0x" + "b" * 64,
        },
    ],
])
def test_invalid_capability_rejected(monkeypatch, records):
    credentials = {
        "account_id": "672",
        "address": "test-address",
    }

    monkeypatch.setattr(
        af, "_post_json",
        lambda *args: records,
    )

    with pytest.raises(ValueError):
        af._resolve_leverage_cap_id(credentials)


def test_capability_failure_prevents_write(
    venue, monkeypatch
):
    credentials, state = venue

    def reject(c):
        raise ValueError("Account mismatch")

    monkeypatch.setattr(
        af, "_resolve_leverage_cap_id", reject
    )

    result = af._set_leverage(
        credentials, leverage_request()
    )

    assert not result.success
    assert state["writes"] == []
