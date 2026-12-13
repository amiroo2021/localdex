from copy import deepcopy
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_hyperliquid_spot_agent as ladder

from test_hyperliquid_spot_ladder_integration import instrument


def valid_child():
    return {
        "symbol": "SOLUSDC",
        "side": "BUY",
        "type": "LIMIT",
        "quantity": "1.234",
        "price": "58.965",
        "client_order_id": "test-child",
    }


@pytest.mark.parametrize("changes,expected", [
    ({}, None),
    ({"price": "58.96551"}, "PRICE_SIGNIFICANT_FIGURES_INVALID"),
    ({"price": "58.965001"}, "PRICE_PRECISION_INVALID"),
    ({"quantity": "1.2345"}, "QUANTITY_PRECISION_INVALID"),
    ({"quantity": "0.001"}, "NOTIONAL_BELOW_MINIMUM"),
    ({"price": "123456"}, None),
    ({"price": "NaN"}, "NON_POSITIVE_NUMERIC_VALUE"),
    ({"quantity": "Infinity"}, "NON_POSITIVE_NUMERIC_VALUE"),
    ({"quantity": "-1"}, "NON_POSITIVE_NUMERIC_VALUE"),
    ({"price": "invalid"}, "INVALID_NUMERIC_VALUE"),
    ({"symbol": "BTCUSDC"}, "MIXED_SYMBOLS"),
    ({"side": "SELL"}, "MIXED_SIDES"),
    ({"type": "MARKET"}, "MARKET_NOT_ALLOWED"),
    ({"client_order_id": ""}, "MISSING_CLIENT_ORDER_ID"),
])
def test_child_validation(changes, expected):
    child = valid_child()
    child.update(changes)

    original = deepcopy(child)

    actual = ladder._ladder_validate_child(
        child,
        expected_symbol="SOLUSDC",
        expected_side="BUY",
        instrument=instrument(3),
    )

    assert actual == expected
    assert child == original


@pytest.mark.parametrize("changes,expected", [
    ({"price": "58.96551"}, "PRICE_SIGNIFICANT_FIGURES_INVALID"),
    ({"quantity": "1.2345"}, "QUANTITY_PRECISION_INVALID"),
    ({"quantity": "0.001"}, "NOTIONAL_BELOW_MINIMUM"),
    ({"type": "MARKET"}, "LIMIT_ONLY"),
])
def test_invalid_child_stops_before_submission(
    monkeypatch, changes, expected
):
    market = instrument(3)

    monkeypatch.setattr(
        ladder, "_lookup_credentials",
        Mock(return_value=("test-wallet", "test-secret"))
    )

    monkeypatch.setattr(
        ladder, "_market",
        Mock(return_value=market)
    )

    forbidden = Mock(
        side_effect=AssertionError(
            "Invalid ladder reached execution"
        )
    )

    for name in (
        "_fetch_spot_balances",
        "_build_exchange_client",
        "_ladder_persist_atomic",
        "_submit_batch",
    ):
        monkeypatch.setattr(ladder, name, forbidden)

    error = Mock(return_value="REJECTED")
    monkeypatch.setattr(ladder, "_error", error)

    child = valid_child()
    child.update(changes)

    result = ladder._ladder("TEST", {
        "children": [valid_child(), child],
        "instrument": {
            "size_step": "0.00000001",
            "price_tick": "0.00000001",
            "min_notional": "0",
            "max_significant_figures": 20,
            "max_decimal_places": 8,
        },
    })

    assert result == "REJECTED"
    assert error.call_args.args[2] == expected
    forbidden.assert_not_called()


@pytest.mark.parametrize("children", [
    [None],
    ["invalid"],
    [valid_child(), None],
])
def test_malformed_children(monkeypatch, children):
    monkeypatch.setattr(
        ladder, "_lookup_credentials",
        Mock(return_value=("test-wallet", "test-secret"))
    )

    forbidden = Mock(
        side_effect=AssertionError(
            "Malformed ladder reached execution"
        )
    )

    for name in (
        "_market",
        "_fetch_spot_balances",
        "_build_exchange_client",
        "_ladder_persist_atomic",
        "_submit_batch",
    ):
        monkeypatch.setattr(ladder, name, forbidden)

    error = Mock(return_value="REJECTED")
    monkeypatch.setattr(ladder, "_error", error)

    result = ladder._ladder("TEST", {
        "children": children,
    })

    assert result == "REJECTED"
    assert error.call_args.args[2] == "CHILD_NOT_MAPPING"
    forbidden.assert_not_called()
