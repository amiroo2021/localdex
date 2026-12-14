"""MT5 exact-ticket cancellation revalidation."""

import pytest
import webtrade as W

from test_webtrade_futures_cancel_scope import (
    environment,
    group,
    form,
)


def setup():
    desk, state, writes = environment(
        [group(side="buy"), group(side="sell")],
        exchange="mt5",
    )

    request, count = W.prepare_group_cancellation(
        desk, form("buy", "mt5")
    )

    assert count == 1
    assert request["tickets"] == ["201"]
    assert writes == []

    return desk, state, writes, request


@pytest.mark.parametrize(
    "change",
    ["removed", "added", "replaced", "side_changed"],
)
def test_changed_selected_tickets_block_write(change):
    desk, state, writes, request = setup()

    rows = state.data["pending_orders"]

    if change == "removed":
        rows.pop(0)

    elif change == "added":
        rows.append({
            "symbol": "BTCUSD",
            "side": "buy",
            "ticket": 203,
            "type": "BUY_LIMIT",
        })

    elif change == "replaced":
        rows[0]["ticket"] = 203

    elif change == "side_changed":
        rows[0]["side"] = "sell"
        rows[0]["type"] = "SELL_LIMIT"

    heading, result = W.execute_group_cancellation(
        desk, request
    )

    assert "changed" in heading.lower()
    assert result is None
    assert writes == []


@pytest.mark.parametrize(
    "change",
    ["opposite_added", "opposite_removed",
     "unrelated_added", "unchanged", "reordered"],
)
def test_unrelated_changes_preserve_exact_cancellation(change):
    desk, state, writes, request = setup()

    rows = state.data["pending_orders"]

    if change == "opposite_added":
        rows.append({
            "symbol": "BTCUSD",
            "side": "sell",
            "ticket": 203,
            "type": "SELL_LIMIT",
        })

    elif change == "opposite_removed":
        rows.pop(1)

    elif change == "unrelated_added":
        rows.append({
            "symbol": "ETHUSD",
            "side": "buy",
            "ticket": 203,
            "type": "BUY_LIMIT",
        })

    elif change == "reordered":
        rows.reverse()

    heading, result = W.execute_group_cancellation(
        desk, request
    )

    assert result is not None
    assert len(writes) == 1
    assert writes[0]["tickets"] == ["201"]
    assert writes[0]["symbol"] == "BTCUSD"
    assert writes[0]["side"] == "buy"
    assert writes[0]["dry_run"] is False


@pytest.mark.parametrize(
    "tickets",
    [None, [], ["201", "201"], ["0"], ["abc"], [201]],
)
def test_invalid_reviewed_tickets_block_write(tickets):
    desk, state, writes, request = setup()

    request["tickets"] = tickets

    heading, result = W.execute_group_cancellation(
        desk, request
    )

    assert "changed" in heading.lower()
    assert result is None
    assert writes == []


@pytest.mark.parametrize(
    "failure",
    ["unsuccessful", "wrong_account", "wrong_operation",
     "runtime_error"],
)
def test_unavailable_fresh_state_blocks_cancellation(failure):
    desk, state, writes, request = setup()

    if failure == "unsuccessful":
        state.success = False

    elif failure == "wrong_account":
        state.account = "wrong"

    elif failure == "wrong_operation":
        state.operation = "balance"

    elif failure == "runtime_error":
        desk.execute.side_effect = RuntimeError(
            "synthetic state failure"
        )

    desk.reset_mock()

    heading, result = W.execute_group_cancellation(
        desk, request
    )

    assert "changed" in heading.lower()
    assert result is None
    assert writes == []

    assert desk.execute.call_count == 1

    assert desk.execute.call_args.args[0][
        "operation"
    ] == "positions_orders"
