"""Non-MT5 futures position scope safety."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import webtrade as W


def position(symbol="BTCUSD", side="long", size="1"):
    return SimpleNamespace(
        symbol=symbol,
        side=side,
        size=size,
        entry_price="40000",
        mark="41000",
        pnl="1000",
        tp="50000",
        sl="35000",
        ticket=None,
        position_id=None,
    )


def environment(monkeypatch, rows):

    state = SimpleNamespace(
        positions=list(rows),
        writes=[],
    )

    desk = Mock()

    desk.capabilities.return_value = {
        "positions_orders",
        "close_position",
        "set_tp",
        "set_sl",
    }

    def read_state(desk_arg, selection):
        return SimpleNamespace(
            positions=list(state.positions)
        )

    monkeypatch.setattr(
        W,
        "non_mt5_position_state",
        read_state,
    )

    def execute(request):

        state.writes.append(dict(request))

        return SimpleNamespace(
            success=True,
            operation=request["operation"],
            exchange=request["exchange"],
            account=request["account"],
            position_action=SimpleNamespace(
                operation=request["operation"],
                symbol=request["symbol"],
                side=request["side"],
                verified=True,
                status="success",
            ),
        )

    desk.execute.side_effect = execute

    return desk, state


def form(action, side="buy"):
    return {
        "exchange": "example",
        "account": "TEST",
        "chain": "",
        "symbol": "BTCUSD",
        "side": side,
        "action": action,
        "price": (
            "" if action == "close_position"
            else "45000"
        ),
    }


ACTIONS = [
    "close_position",
    "set_tp",
    "set_sl",
]


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_hedged_position_preview_blocked(
    monkeypatch, action, side
):

    desk, state = environment(
        monkeypatch,
        [
            position(side="long"),
            position(side="short"),
        ],
    )

    with pytest.raises(ValueError, match="hedged"):
        W.prepare_non_mt5_position_action(
            desk, form(action, side)
        )

    assert state.writes == []

    desk.execute.assert_not_called()


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_opposite_position_appears_after_preview(
    monkeypatch, action, side
):

    selected_side = (
        "long" if side == "buy" else "short"
    )

    opposite_side = (
        "short" if side == "buy" else "long"
    )

    desk, state = environment(
        monkeypatch,
        [position(side=selected_side)],
    )

    request = W.prepare_non_mt5_position_action(
        desk, form(action, side)
    )

    state.positions.append(
        position(side=opposite_side)
    )

    heading, response = (
        W.execute_non_mt5_position_action(
            desk, request
        )
    )

    assert "changed" in heading.lower()
    assert response is None
    assert state.writes == []

    desk.execute.assert_not_called()


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_unrelated_instrument_does_not_block(
    monkeypatch, action, side
):

    selected_side = (
        "long" if side == "buy" else "short"
    )

    opposite_side = (
        "short" if side == "buy" else "long"
    )

    desk, state = environment(
        monkeypatch,
        [
            position(side=selected_side),
            position(
                symbol="ETHUSD",
                side=opposite_side,
            ),
        ],
    )

    request = W.prepare_non_mt5_position_action(
        desk, form(action, side)
    )

    heading, response = (
        W.execute_non_mt5_position_action(
            desk, request
        )
    )

    assert response is not None
    assert len(state.writes) == 1

    live = state.writes[0]

    assert live["operation"] == action
    assert live["symbol"] == "BTCUSD"
    assert live["side"] == side
    assert live["dry_run"] is False

    assert "_web_position_snapshot" not in live

    desk.execute.assert_called_once()


@pytest.mark.parametrize(
    "alias",
    ["btcusd", "BTC/USD", "btc/usd"],
)
def test_opposite_symbol_alias_blocked(
    monkeypatch, alias
):

    desk, state = environment(
        monkeypatch,
        [
            position(side="long"),
            position(symbol=alias, side="short"),
        ],
    )

    with pytest.raises(ValueError):
        W.prepare_non_mt5_position_action(
            desk, form("close_position")
        )

    desk.execute.assert_not_called()


def test_duplicate_same_side_blocked(monkeypatch):

    desk, state = environment(
        monkeypatch,
        [
            position(side="long"),
            position(side="long"),
        ],
    )

    with pytest.raises(ValueError):
        W.prepare_non_mt5_position_action(
            desk, form("close_position")
        )

    desk.execute.assert_not_called()


def test_zero_opposite_position_not_blocked(
    monkeypatch
):

    desk, state = environment(
        monkeypatch,
        [
            position(side="long"),
            position(side="short", size="0"),
        ],
    )

    request = W.prepare_non_mt5_position_action(
        desk, form("close_position")
    )

    assert request["side"] == "buy"

    desk.execute.assert_not_called()


def test_hedged_management_controls_disabled(
    monkeypatch
):

    desk, state = environment(
        monkeypatch,
        [
            position(side="long"),
            position(side="short"),
        ],
    )

    session = SimpleNamespace(
        authenticated=True,
        csrf="synthetic-csrf",
    )

    html = W.non_mt5_position_controls(
        session,
        desk,
        {
            "exchange": "example",
            "account": "TEST",
            "chain": "",
        },
    )

    assert "hedged position scope" in html.lower()

    assert "/futures/position-preview" not in html

    desk.execute.assert_not_called()


def test_unhedged_management_controls_available(
    monkeypatch
):

    desk, state = environment(
        monkeypatch,
        [position(side="long")],
    )

    session = SimpleNamespace(
        authenticated=True,
        csrf="synthetic-csrf",
    )

    html = W.non_mt5_position_controls(
        session,
        desk,
        {
            "exchange": "example",
            "account": "TEST",
            "chain": "",
        },
    )

    assert html.count(
        "/futures/position-preview"
    ) == 3

    desk.execute.assert_not_called()
