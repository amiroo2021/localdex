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


def cancellation_desk(exchange="mt5"):
    d = Mock()
    d.list_exchanges.return_value = [exchange]
    d.list_accounts.return_value = ["account1"]
    d.capabilities.return_value = [
        "positions_orders", "cancel_order_group"
    ]
    d.execute.return_value = SimpleNamespace(
        success=True,
        operation="positions_orders",
        exchange=exchange,
        account="account1",
        order_groups=[],
        data={"pending_orders": [
            {"symbol": "BTCUSD", "side": "buy",
             "ticket": 101, "type": "BUY_LIMIT"},
            {"symbol": "BTCUSD", "side": "buy",
             "ticket": 102, "type": "BUY_STOP"},
            {"symbol": "BTCUSD", "side": "sell",
             "ticket": 103},
            {"symbol": "ETHUSD", "side": "buy",
             "ticket": 104},
        ]},
    )
    return d


def cancellation_form(exchange="mt5"):
    return {
        "exchange": exchange,
        "account": "account1",
        "chain": "",
        "symbol": "BTCUSD",
        "side": "buy",
        "order_type": "",
    }


def test_mt5_all_pending_types_same_side():
    d = cancellation_desk()

    request, count = W.prepare_group_cancellation(
        d, cancellation_form()
    )

    assert count == 2
    assert request == {
        "operation": "cancel_order_group",
        "exchange": "mt5",
        "account": "account1",
        "symbol": "BTCUSD",
        "side": "buy",
        "tickets": ["101", "102"],
    }

    assert d.execute.call_count == 1
    assert d.execute.call_args.args[0]["operation"] == (
        "positions_orders"
    )


def test_mt5_opposite_side_preserved():
    d = cancellation_desk()
    form = cancellation_form()
    form["side"] = "sell"

    request, count = W.prepare_group_cancellation(d, form)

    assert count == 1
    assert request["tickets"] == ["103"]


def test_mt5_other_instrument_preserved():
    d = cancellation_desk()
    form = cancellation_form()
    form["symbol"] = "ETHUSD"

    request, count = W.prepare_group_cancellation(d, form)

    assert count == 1
    assert request["tickets"] == ["104"]


def test_mt5_missing_ticket_rejected():
    d = cancellation_desk()
    d.execute.return_value.data["pending_orders"][0].pop("ticket")

    with pytest.raises(ValueError):
        W.prepare_group_cancellation(d, cancellation_form())


def test_mt5_duplicate_ticket_rejected():
    d = cancellation_desk()
    rows = d.execute.return_value.data["pending_orders"]
    rows.append(dict(rows[0]))

    with pytest.raises(ValueError):
        W.prepare_group_cancellation(d, cancellation_form())


def test_mt5_type_filter_rejected():
    d = cancellation_desk()
    form = cancellation_form()
    form["order_type"] = "LIMIT"

    with pytest.raises(ValueError):
        W.prepare_group_cancellation(d, form)


def test_non_mt5_order_type_preserved():
    d = cancellation_desk("example")

    d.execute.return_value.order_groups = [
        SimpleNamespace(
            symbol="BTCUSD", side="buy",
            display_type="LIMIT", order_count=10,
        ),
        SimpleNamespace(
            symbol="BTCUSD", side="buy",
            display_type="STOP", order_count=3,
        ),
    ]

    form = cancellation_form("example")
    form["order_type"] = "LIMIT"

    with pytest.raises(ValueError):
        W.prepare_group_cancellation(d, form)

    assert all(
        call.args[0]["operation"] == "positions_orders"
        for call in d.execute.call_args_list
    )


def test_group_cancel_requires_capability():
    d = cancellation_desk()
    d.capabilities.return_value = ["positions_orders"]

    with pytest.raises(ValueError):
        W.prepare_group_cancellation(d, cancellation_form())

    d.execute.assert_not_called()


def test_group_cancel_live_exact_scope():
    d = cancellation_desk()
    request, count = W.prepare_group_cancellation(
        d, cancellation_form()
    )

    state = d.execute.return_value
    d.reset_mock()

    result = SimpleNamespace(
        verified=True,
        targeted_order_count=2,
        cancelled_order_count=2,
        remaining_target_count=0,
        status="success",
    )

    response = SimpleNamespace(
        operation="cancel_order_group",
        exchange="mt5",
        account="account1",
        success=True,
        cancel_group=result,
    )

    d.execute.side_effect = [state, response]

    heading, returned = W.execute_group_cancellation(
        d, request
    )

    assert heading == "Cancellation verified"
    assert returned is result

    assert d.execute.call_count == 2

    assert d.execute.call_args_list[0].args[0] == {
        "operation": "positions_orders",
        "exchange": "mt5",
        "account": "account1",
    }

    assert d.execute.call_args_list[1].args[0] == {
        **request, "dry_run": False,
    }


def test_group_cancel_timeout_not_retried():
    d = cancellation_desk()
    request, count = W.prepare_group_cancellation(
        d, cancellation_form()
    )

    state = d.execute.return_value
    d.reset_mock()
    d.execute.side_effect = [state, TimeoutError()]

    with pytest.raises(TimeoutError):
        W.execute_group_cancellation(d, request)

    assert d.execute.call_count == 2

    assert d.execute.call_args_list[0].args[0][
        "operation"
    ] == "positions_orders"

    assert d.execute.call_args_list[1].args[0] == {
        **request, "dry_run": False,
    }


def test_cancel_request_cannot_execute_as_new_order():
    d = Mock()

    outcome, result = W.execute_confirmed_futures_order(
        d, {"operation": "cancel_order_group"}
    )

    assert outcome == "uncertain"
    assert result is None
    d.execute.assert_not_called()


def test_new_order_cannot_execute_as_cancellation():
    d = Mock()

    with pytest.raises(ValueError):
        W.execute_group_cancellation(
            d, {"operation": "new_order"}
        )

    d.execute.assert_not_called()


def mt5_management_desk():
    d = Mock()
    d.list_exchanges.return_value = ["mt5"]
    d.list_accounts.return_value = ["account1"]
    d.capabilities.return_value = [
        "positions_orders",
        "close_position",
        "set_tp",
        "set_sl",
    ]

    def position(symbol, side, tickets):
        return SimpleNamespace(
            symbol=symbol,
            side=side,
            tickets=tickets,
            count=len(tickets),
            size="0.2",
            entry_price="50000",
            pnl="10",
            tp=None,
            sl=None,
        )

    d.execute.return_value = SimpleNamespace(
        success=True,
        operation="positions_orders",
        exchange="mt5",
        account="account1",
        positions=[
            position("BTCUSD", "long", [101, 102]),
            position("BTCUSD", "short", [103]),
            position("ETHUSD", "long", [104]),
            position("BTCUSD", "long", [105]),
        ],
    )

    return d


def mt5_management_form(action="close_position", price=""):
    return {
        "exchange": "mt5",
        "account": "account1",
        "chain": "",
        "symbol": "BTCUSD",
        "side": "buy",
        "action": action,
        "price": price,
    }


@pytest.mark.parametrize("action,price", [
    ("close_position", ""),
    ("set_tp", "65000"),
    ("set_sl", "45000"),
])
def test_mt5_position_action_complete_group(action, price):
    d = mt5_management_desk()

    request = W.prepare_mt5_position_action(
        d, mt5_management_form(action, price)
    )

    assert request["operation"] == action
    assert request["symbol"] == "BTCUSD"
    assert request["side"] == "buy"
    assert request["tickets"] == [101, 102, 105]

    assert "ticket" not in request
    assert "magic" not in request
    assert "volume" not in request

    if price:
        assert request["price"] == price
    else:
        assert "price" not in request

    assert d.execute.call_count == 1
    assert d.execute.call_args.args[0]["operation"] == (
        "positions_orders"
    )


@pytest.mark.parametrize("side,tickets", [
    ("buy", [101, 102, 105]),
    ("sell", [103]),
])
def test_mt5_position_side_isolation(side, tickets):
    d = mt5_management_desk()
    form = mt5_management_form()
    form["side"] = side

    request = W.prepare_mt5_position_action(d, form)
    assert request["tickets"] == tickets


def test_mt5_position_instrument_isolation():
    d = mt5_management_desk()
    form = mt5_management_form()
    form["symbol"] = "ETHUSD"

    request = W.prepare_mt5_position_action(d, form)
    assert request["tickets"] == [104]


@pytest.mark.parametrize("price", [
    "", "0", "-1", "NaN", "Infinity", "abc",
])
def test_mt5_invalid_protection_price(price):
    d = mt5_management_desk()

    with pytest.raises(ValueError):
        W.prepare_mt5_position_action(
            d, mt5_management_form("set_tp", price)
        )


def test_mt5_incomplete_position_group():
    d = mt5_management_desk()
    d.execute.return_value.positions[0].count = 3

    with pytest.raises(ValueError):
        W.prepare_mt5_position_action(
            d, mt5_management_form()
        )


def test_mt5_duplicate_position_ticket():
    d = mt5_management_desk()
    d.execute.return_value.positions[1].tickets = [101]

    with pytest.raises(ValueError):
        W.prepare_mt5_position_action(
            d, mt5_management_form()
        )


def test_mt5_unsupported_position_action():
    d = mt5_management_desk()
    d.capabilities.return_value = ["positions_orders"]

    with pytest.raises(ValueError):
        W.prepare_mt5_position_action(
            d, mt5_management_form()
        )

    d.execute.assert_not_called()


def test_mt5_changed_position_group_no_write():
    d = mt5_management_desk()

    request = W.prepare_mt5_position_action(
        d, mt5_management_form()
    )

    row = d.execute.return_value.positions[0]
    row.tickets.append(106)
    row.count += 1

    d.reset_mock()

    heading, response = W.execute_mt5_position_action(
        d, request
    )

    assert "changed" in heading
    assert response is None
    assert d.execute.call_count == 1
    assert d.execute.call_args.args[0]["operation"] == (
        "positions_orders"
    )


@pytest.mark.parametrize("action,price", [
    ("close_position", ""),
    ("set_tp", "65000"),
    ("set_sl", "45000"),
])
def test_mt5_position_live_request(action, price):
    d = mt5_management_desk()

    request = W.prepare_mt5_position_action(
        d, mt5_management_form(action, price)
    )

    state = d.execute.return_value

    result = SimpleNamespace(
        success=True,
        operation=action,
        exchange="mt5",
        account="account1",
        position_action=SimpleNamespace(
            operation=action,
            symbol="BTCUSD",
            verified=True,
            status="success",
        ),
    )

    d.reset_mock()
    d.execute.side_effect = [state, result]

    heading, response = W.execute_mt5_position_action(
        d, request
    )

    assert heading == "Backend reports verified success"
    assert response is result
    assert d.execute.call_count == 2
    assert d.execute.call_args.args[0] == {
        **request,
        "dry_run": False,
    }

    live = d.execute.call_args.args[0]

    assert "tp" not in live
    assert "sl" not in live
    assert "ticket" not in live


def test_mt5_position_timeout_no_retry():
    d = mt5_management_desk()

    request = W.prepare_mt5_position_action(
        d, mt5_management_form()
    )

    state = d.execute.return_value
    d.reset_mock()
    d.execute.side_effect = [state, TimeoutError()]

    with pytest.raises(TimeoutError):
        W.execute_mt5_position_action(d, request)

    assert d.execute.call_count == 2


def test_mt5_position_wrong_confirmation_type():
    d = Mock()

    with pytest.raises(ValueError):
        W.execute_mt5_position_action(
            d, {"operation": "new_order", "exchange": "mt5"}
        )

    d.execute.assert_not_called()


def non_mt5_management_desk():
    d = mt5_management_desk()

    d.list_exchanges.return_value = ["example"]
    state = d.execute.return_value
    state.exchange = "example"

    state.positions = [
        state.positions[0],
        state.positions[1],
        state.positions[2],
    ]

    # Non-MT5 ordinary execution fixture is unhedged.
    state.positions[1].symbol = "SOLUSD"

    for row in state.positions:
        row.tickets = None
        row.count = None

    return d


def non_mt5_management_form(action="close_position", price=""):
    form = mt5_management_form(action, price)
    form["exchange"] = "example"
    return form


@pytest.mark.parametrize("action,price", [
    ("close_position", ""),
    ("set_tp", "65000"),
    ("set_sl", "45000"),
])
def test_non_mt5_position_request(action, price):
    d = non_mt5_management_desk()

    request = W.prepare_position_action(
        d, non_mt5_management_form(action, price)
    )

    assert request["operation"] == action
    assert request["symbol"] == "BTCUSD"
    assert request["side"] == "buy"
    assert request["exchange"] == "example"
    assert request["account"] == "account1"

    assert "tickets" not in request
    assert "volume" not in request
    assert "dry_run" not in request

    if price:
        assert request["price"] == price
    else:
        assert "price" not in request

    assert d.execute.call_count == 1


@pytest.mark.parametrize("symbol,side", [
    ("SOLUSD", "sell"),
    ("ETHUSD", "buy"),
])
def test_non_mt5_position_selection(symbol, side):
    d = non_mt5_management_desk()
    form = non_mt5_management_form()
    form["symbol"] = symbol
    form["side"] = side

    request = W.prepare_position_action(d, form)

    assert request["symbol"] == symbol
    assert request["side"] == side


def test_non_mt5_ambiguous_position_rejected():
    d = non_mt5_management_desk()
    rows = d.execute.return_value.positions
    rows.append(rows[0])

    with pytest.raises(ValueError):
        W.prepare_position_action(
            d, non_mt5_management_form()
        )


def test_non_mt5_missing_position_rejected():
    d = non_mt5_management_desk()
    form = non_mt5_management_form()
    form["symbol"] = "UNKNOWN"

    with pytest.raises(ValueError):
        W.prepare_position_action(d, form)


def test_non_mt5_unsupported_action_rejected():
    d = non_mt5_management_desk()
    d.capabilities.return_value = ["positions_orders"]

    with pytest.raises(ValueError):
        W.prepare_position_action(
            d, non_mt5_management_form()
        )

    d.execute.assert_not_called()


@pytest.mark.parametrize("price", [
    "", "0", "-1", "NaN", "Infinity", "abc",
])
def test_non_mt5_invalid_protection_price(price):
    d = non_mt5_management_desk()

    with pytest.raises(ValueError):
        W.prepare_position_action(
            d, non_mt5_management_form("set_tp", price)
        )


@pytest.mark.parametrize("field,value", [
    ("size", "0.3"),
    ("entry_price", "51000"),
    ("tp", "70000"),
    ("sl", "40000"),
])
def test_non_mt5_changed_position_no_write(field, value):
    d = non_mt5_management_desk()

    request = W.prepare_position_action(
        d, non_mt5_management_form()
    )

    setattr(
        d.execute.return_value.positions[0],
        field, value
    )

    d.reset_mock()

    heading, response = W.execute_non_mt5_position_action(
        d, request
    )

    assert "changed" in heading
    assert response is None
    assert d.execute.call_count == 1
    assert d.execute.call_args.args[0]["operation"] == (
        "positions_orders"
    )


@pytest.mark.parametrize("action,price", [
    ("close_position", ""),
    ("set_tp", "65000"),
    ("set_sl", "45000"),
])
def test_non_mt5_exact_live_request(action, price):
    d = non_mt5_management_desk()

    request = W.prepare_position_action(
        d, non_mt5_management_form(action, price)
    )

    state = d.execute.return_value

    result = SimpleNamespace(
        success=True,
        operation=action,
        exchange="example",
        account="account1",
        position_action=SimpleNamespace(
            operation=action,
            symbol="BTCUSD",
            side="long",
            verified=True,
            status="success",
        ),
    )

    d.reset_mock()
    d.execute.side_effect = [state, result]

    heading, response = W.execute_non_mt5_position_action(
        d, request
    )

    assert heading == "Backend reports verified success"
    assert response is result
    assert d.execute.call_count == 2

    expected = dict(request)
    expected.pop("_web_position_snapshot")
    expected["dry_run"] = False

    assert d.execute.call_args.args[0] == expected


def test_non_mt5_unverified_response():
    d = non_mt5_management_desk()

    request = W.prepare_position_action(
        d, non_mt5_management_form()
    )

    state = d.execute.return_value

    result = SimpleNamespace(
        success=True,
        operation="close_position",
        exchange="example",
        account="account1",
        position_action=None,
    )

    d.reset_mock()
    d.execute.side_effect = [state, result]

    heading, response = W.execute_non_mt5_position_action(
        d, request
    )

    assert heading == "Position action not fully confirmed"
    assert response is result
    assert d.execute.call_count == 2


def test_non_mt5_timeout_not_retried():
    d = non_mt5_management_desk()

    request = W.prepare_position_action(
        d, non_mt5_management_form()
    )

    state = d.execute.return_value
    d.reset_mock()
    d.execute.side_effect = [state, TimeoutError()]

    with pytest.raises(TimeoutError):
        W.execute_non_mt5_position_action(d, request)

    assert d.execute.call_count == 2


def test_position_dispatch_preserves_mt5():
    d = mt5_management_desk()

    request = W.prepare_position_action(
        d, mt5_management_form()
    )

    assert request["tickets"] == [101, 102, 105]
    assert "_web_position_snapshot" not in request


def test_non_mt5_controls_respect_capabilities():
    d = non_mt5_management_desk()

    d.capabilities.return_value = [
        "positions_orders", "set_tp"
    ]

    session = SimpleNamespace(csrf="synthetic-csrf")

    body = W.non_mt5_position_controls(
        session, d, {
            "exchange": "example",
            "account": "account1",
            "chain": "",
        }
    )

    assert 'value="set_tp"' in body
    assert 'value="set_sl"' not in body
    assert 'value="close_position"' not in body


def test_non_mt5_review_contains_live_confirmation():
    d = non_mt5_management_desk()

    request = W.prepare_position_action(
        d, non_mt5_management_form("set_tp", "65000")
    )

    session = SimpleNamespace(csrf="synthetic-csrf")

    body = W.position_action_review(
        session, request, "synthetic-confirmation"
    )

    assert "/futures/position-confirm" in body
    assert "Confirm Live" in body
    assert "65000" in body
    assert "synthetic-confirmation" in body
    assert "_web_position_snapshot" not in body


def test_non_mt5_wrong_operation_rejected():
    d = Mock()

    with pytest.raises(ValueError):
        W.execute_non_mt5_position_action(
            d, {
                "operation": "new_order",
                "exchange": "example",
            }
        )

    d.execute.assert_not_called()


@pytest.mark.parametrize("action,price", [
    ("close_position", ""),
    ("set_tp", "65000"),
    ("set_sl", "45000"),
])
def test_non_mt5_canonical_result_without_side(action, price):
    d = non_mt5_management_desk()

    request = W.prepare_position_action(
        d, non_mt5_management_form(action, price)
    )

    state = d.execute.return_value

    result = SimpleNamespace(
        success=True,
        operation=action,
        exchange="example",
        account="account1",
        position_action=SimpleNamespace(
            operation=action,
            symbol="BTCUSD",
            verified=True,
            status="success",
        ),
    )

    d.reset_mock()
    d.execute.side_effect = [state, result]

    heading, response = W.execute_non_mt5_position_action(
        d, request
    )

    assert heading == "Backend reports verified success"
    assert response is result
    assert d.execute.call_count == 2


def test_non_mt5_contradictory_result_side():
    d = non_mt5_management_desk()

    request = W.prepare_position_action(
        d, non_mt5_management_form()
    )

    state = d.execute.return_value

    result = SimpleNamespace(
        success=True,
        operation="close_position",
        exchange="example",
        account="account1",
        position_action=SimpleNamespace(
            operation="close_position",
            symbol="BTCUSD",
            side="short",
            verified=True,
            status="success",
        ),
    )

    d.reset_mock()
    d.execute.side_effect = [state, result]

    heading, response = W.execute_non_mt5_position_action(
        d, request
    )

    assert heading == "Position action not fully confirmed"
    assert response is result
    assert d.execute.call_count == 2


def non_mt5_cancel_desk():
    d = cancellation_desk("example")

    d.execute.return_value.order_groups = [
        SimpleNamespace(
            symbol="BTCUSD",
            side="buy",
            display_type="LIMIT",
            classification="entry_limit",
            reduce_only=False,
            order_count=2,
            order_ids=["a", "b"],
            total_size="0.2",
            vwap="50000",
            min_price="49000",
            max_price="51000",
        ),
    ]

    return d


def non_mt5_cancel_form():
    form = cancellation_form("example")
    form["order_type"] = "LIMIT"
    return form


def test_non_mt5_single_cancel_scope():
    d = non_mt5_cancel_desk()

    request, count = W.prepare_group_cancellation(
        d, non_mt5_cancel_form()
    )

    assert count == 2
    assert request["order_type"] == "LIMIT"
    assert "_web_cancel_snapshot" in request
    assert "tickets" not in request

    assert all(
        call.args[0]["operation"] == "positions_orders"
        for call in d.execute.call_args_list
    )


@pytest.mark.parametrize("field,value", [
    ("reduce_only", True),
    ("classification", "take_profit"),
    ("classification", "stop_loss"),
    ("order_ids", ["a"]),
    ("order_ids", ["a", "a"]),
])
def test_non_mt5_unsafe_cancel_scope(field, value):
    d = non_mt5_cancel_desk()

    setattr(
        d.execute.return_value.order_groups[0],
        field, value
    )

    with pytest.raises(ValueError):
        W.prepare_group_cancellation(
            d, non_mt5_cancel_form()
        )


@pytest.mark.parametrize("field,value", [
    ("order_count", 3),
    ("order_ids", ["a", "c"]),
    ("total_size", "0.3"),
    ("vwap", "52000"),
])
def test_non_mt5_cancel_scope_changed(field, value):
    d = non_mt5_cancel_desk()

    request, _ = W.prepare_group_cancellation(
        d, non_mt5_cancel_form()
    )

    setattr(
        d.execute.return_value.order_groups[0],
        field, value
    )

    d.reset_mock()

    heading, result = W.execute_group_cancellation(
        d, request
    )

    assert "changed" in heading
    assert result is None

    assert all(
        call.args[0]["operation"] == "positions_orders"
        for call in d.execute.call_args_list
    )


def test_non_mt5_new_protective_group_blocks_cancel():
    d = non_mt5_cancel_desk()

    request, _ = W.prepare_group_cancellation(
        d, non_mt5_cancel_form()
    )

    d.execute.return_value.order_groups.append(
        SimpleNamespace(
            symbol="BTCUSD",
            side="buy",
            display_type="STOP",
            order_count=1,
            reduce_only=True,
        )
    )

    d.reset_mock()

    heading, result = W.execute_group_cancellation(
        d, request
    )

    assert "changed" in heading
    assert result is None
    assert d.execute.call_count == 1


def test_non_mt5_cancel_preserves_other_scopes():
    d = non_mt5_cancel_desk()

    d.execute.return_value.order_groups.extend([
        SimpleNamespace(
            symbol='SOLUSD',
            side="sell",
            display_type="STOP",
            order_count=1,
        ),
        SimpleNamespace(
            symbol="ETHUSD",
            side="buy",
            display_type="LIMIT",
            order_count=3,
        ),
    ])

    request, count = W.prepare_group_cancellation(
        d, non_mt5_cancel_form()
    )

    assert count == 2
    assert request["symbol"] == "BTCUSD"
    assert request["side"] == "buy"


def test_non_mt5_cancel_exact_live_request():
    d = non_mt5_cancel_desk()

    request, _ = W.prepare_group_cancellation(
        d, non_mt5_cancel_form()
    )

    state = d.execute.return_value

    result = SimpleNamespace(
        verified=True,
        targeted_order_count=2,
        cancelled_order_count=2,
        remaining_target_count=0,
        status="success",
    )

    response = SimpleNamespace(
        operation="cancel_order_group",
        exchange="example",
        account="account1",
        success=True,
        cancel_group=result,
    )

    d.reset_mock()
    d.execute.side_effect = [state, response]

    heading, returned = W.execute_group_cancellation(
        d, request
    )

    assert heading == "Cancellation verified"
    assert returned is result

    expected = dict(request)
    expected.pop("_web_cancel_snapshot")
    expected["dry_run"] = False

    assert d.execute.call_count == 2
    assert d.execute.call_args.args[0] == expected


def test_non_mt5_cancel_missing_snapshot():
    d = non_mt5_cancel_desk()

    with pytest.raises(ValueError):
        W.execute_group_cancellation(d, {
            "operation": "cancel_order_group",
            "exchange": "example",
        })

    d.execute.assert_not_called()
