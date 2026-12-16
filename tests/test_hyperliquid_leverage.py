import pytest

from plugins.trade.leverage import LeverageInfo, positive_integer
from plugins.trade.agents import x_hyperliquid_agent as hl


@pytest.fixture
def venue(monkeypatch):
    state = {
        "current": 20,
        "maximum": 40,
        "mode": "cross",
        "writes": [],
        "apply": True,
    }

    symbol = "xyz:TEST"
    wallet = "0x" + "1" * 40

    monkeypatch.setattr(
        hl, "_lookup_credentials",
        lambda alias: (wallet, "synthetic-secret"),
    )
    monkeypatch.setattr(
        hl, "_fetch_perp_market_candidates",
        lambda: [{
            "route_symbol": symbol,
            "dex": "xyz",
        }],
    )

    def post(payload):
        if payload["type"] == "meta":
            assert payload["dex"] == "xyz"
            return {
                "universe": [{
                    "name": symbol,
                    "maxLeverage": state["maximum"],
                }]
            }

        assert payload == {
            "type": "activeAssetData",
            "user": wallet,
            "coin": symbol,
        }

        return {
            "user": wallet,
            "coin": symbol,
            "leverage": {
                "type": state["mode"],
                "value": state["current"],
            },
        }

    class Client:
        def update_leverage(self, leverage, name, is_cross):
            state["writes"].append(
                (leverage, name, is_cross)
            )
            if state["apply"]:
                state["current"] = leverage
            return {"status": "ok"}

    monkeypatch.setattr(hl, "_post_info", post)
    monkeypatch.setattr(
        hl, "_build_exchange_client",
        lambda account: (Client(), wallet, None),
    )
    monkeypatch.setattr(hl.time, "sleep", lambda _: None)

    return state


def request(**extra):
    return {
        "operation": "set_leverage",
        "account": "TEST",
        "symbol": "xyz:TEST",
        "leverage": 40,
        "confirmed": True,
        "expected_current": 20,
        "expected_margin_mode": "cross",
        **extra,
    }


def test_read_without_position(venue):
    result = hl.execute({
        "operation": "get_leverage",
        "account": "TEST",
        "symbol": "xyz:TEST",
    })

    assert result.success
    assert result.data["leverage"] == {
        "symbol": "xyz:TEST",
        "current": 20,
        "maximum": 40,
        "margin_mode": "cross",
    }
    assert venue["writes"] == []


def test_change_to_maximum(venue):
    result = hl.execute(request())

    assert result.success
    assert result.data["verified"] is True
    assert venue["writes"] == [
        (40, "xyz:TEST", True)
    ]


def test_reduce_from_maximum(venue):
    venue["current"] = 40
    result = hl.execute(request(
        leverage=10,
        expected_current=40,
    ))
    assert result.success
    assert venue["current"] == 10


def test_preserve_isolated(venue):
    venue["mode"] = "isolated"

    result = hl.execute(request(
        expected_margin_mode="isolated",
    ))

    assert result.success
    assert venue["writes"] == [
        (40, "xyz:TEST", False)
    ]


@pytest.mark.parametrize("extra", [
    {"confirmed": False},
    {"confirmed": "true"},
    {"leverage": 41},
    {"leverage": 0},
    {"leverage": -1},
    {"leverage": "2.5"},
    {"leverage": True},
    {"expected_current": 10},
    {"expected_margin_mode": "isolated"},
    {"symbol": "OTHER"},
])
def test_invalid_request_never_writes(venue, extra):
    result = hl.execute(request(**extra))
    assert not result.success
    assert venue["writes"] == []


def test_same_leverage_no_write(venue):
    result = hl.execute(request(leverage=20))
    assert result.success
    assert result.data["changed"] is False
    assert venue["writes"] == []


def test_acknowledged_but_not_verified(venue):
    venue["apply"] = False

    result = hl.execute(request())

    assert not result.success
    assert result.error.code == "LEVERAGE_VERIFICATION_PENDING"
    assert len(venue["writes"]) == 1


@pytest.mark.parametrize("value", [
    True, False, None, "", "0", "-1", "1.5", "NaN"
])
def test_invalid_leverage(value):
    with pytest.raises(ValueError):
        positive_integer(value)


def test_maximum_validation():
    info = LeverageInfo("BTC", 20, 40, "cross")
    assert info.validate_target("40") == 40
    with pytest.raises(ValueError):
        info.validate_target("41")
