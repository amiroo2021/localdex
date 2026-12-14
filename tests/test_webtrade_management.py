from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import webtrade as W


@pytest.fixture
def desk():
    d = Mock()

    d.capabilities.return_value = [
        "positions_orders",
        "cancel_orders",
        "cancel_order_group",
        "cancel_all_orders",
        "close_position",
        "set_tp",
        "set_sl",
    ]

    d.execute.return_value = SimpleNamespace(
        operation="positions_orders",
        exchange="example",
        account="account1",
        success=True,
        positions=[],
        order_groups=[],
        open_order_count=0,
    )

    return d


def test_position_capabilities():
    assert W.futures_management_actions(
        ["close_position", "set_tp"],
        "manage_positions",
    ) == [
        ("close_position", "Close Position"),
        ("set_tp", "Set Take Profit"),
    ]


def test_cancel_capabilities():
    assert W.futures_management_actions(
        ["cancel_order_group"],
        "cancel_orders",
    ) == [
        ("cancel_order_group", "Cancel Order Group"),
    ]


def test_no_invented_capabilities():
    assert W.futures_management_actions(
        ["balance"], "manage_positions"
    ) == []


@pytest.mark.parametrize("operation,heading", [
    ("cancel_orders", "Cancel Orders"),
    ("manage_positions", "Manage Positions"),
])
def test_management_read_only(desk, operation, heading):
    status, body = W.futures_management_page(
        desk, "example", "account1", "", operation
    )

    assert status == 200
    assert heading in body
    assert "disabled" in body

    desk.execute.assert_called_once_with({
        "operation": "positions_orders",
        "exchange": "example",
        "account": "account1",
    })


def test_chain_preserved(desk):
    W.futures_management_page(
        desk, "example", "account1",
        "test-chain", "manage_positions",
    )

    assert (
        desk.execute.call_args.args[0]["chain"]
        == "test-chain"
    )


def test_unsupported_management(desk):
    desk.capabilities.return_value = ["balance"]

    status, _ = W.futures_management_page(
        desk, "example", "account1",
        "", "manage_positions",
    )

    assert status == 422
    desk.execute.assert_not_called()


def test_unknown_operation(desk):
    status, _ = W.futures_management_page(
        desk, "example", "account1",
        "", "new_order",
    )

    assert status == 404
    desk.execute.assert_not_called()


@pytest.mark.parametrize("field,value", [
    ("success", False),
    ("exchange", "wrong"),
    ("account", "wrong"),
    ("operation", "balance"),
])
def test_invalid_response(desk, field, value):
    setattr(desk.execute.return_value, field, value)

    status, _ = W.futures_management_page(
        desk, "example", "account1",
        "", "manage_positions",
    )

    assert status == 502


def test_private_error_not_exposed(desk):
    desk.execute.side_effect = RuntimeError(
        "private synthetic detail"
    )

    status, body = W.futures_management_page(
        desk, "example", "account1",
        "", "cancel_orders",
    )

    assert status == 502
    assert "private synthetic detail" not in body
