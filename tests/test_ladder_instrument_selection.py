import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Tuple
from unittest.mock import Mock

import pytest


@pytest.fixture
def picker():
    source = Path("plugins/trade/wizard.py").read_text()

    node = next(
        n for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.FunctionDef)
        and n.name == "_pick_instrument_candidate"
    )

    module = ast.Module(body=[node], type_ignores=[])

    namespace = {
        "Any": Any,
        "Tuple": Tuple,
        "Screen": SimpleNamespace,
        "BUTTON_BACK": ("Back", "back"),
        "BUTTON_EXIT": ("Exit", "exit"),
        "_button_row": lambda *args: args,
    }

    exec(
        compile(module, "<instrument-picker>", "exec"),
        namespace,
    )

    return namespace["_pick_instrument_candidate"]


@pytest.fixture
def context():
    state = SimpleNamespace(
        exchange="nado",
        account="test",
        flow="ladder",
        state="instrument_confirm",
        requested_symbol="ZEC",
        resolved_instrument={
            "symbol": "BTC-PERP",
            "minimum_size": "0.001",
            "minimum_notional": "100",
            "contract_size": "999",
        },
        instrument_candidates=[
            {
                "symbol": "ZEC-PERP",
                "price": "666",
            }
        ],
        ladder={
            "confirmed_plan": {"old": True},
            "plan": {"old": True},
        },
        order={},
    )

    fresh = {
        "symbol": "ZEC-PERP",
        "minimum_size": "0.01",
        "minimum_notional": "10",
        "price_increment": "0.01",
        "size_increment": "0.01",
    }

    wizard = Mock()

    wizard._state_for.return_value = state
    wizard._candidate_symbol.side_effect = lambda entry: entry["symbol"]
    wizard._is_mt5.return_value = False

    wizard._instrument_lookup_capabilities.return_value = (
        {"resolve_instrument"},
        None,
    )

    wizard._call_resolve_instrument.return_value = (
        SimpleNamespace(success=True)
    )

    wizard._extract_resolved_native.return_value = "ZEC-PERP"

    wizard._instrument_payload.side_effect = (
        lambda response: dict(fresh)
    )

    return wizard, state, fresh


def test_selected_instrument_replaces_metadata(picker, context):
    wizard, state, fresh = context

    picker(wizard, (1,), 0)

    assert state.resolved_instrument["symbol"] == "ZEC-PERP"
    assert state.resolved_instrument["minimum_size"] == "0.01"
    assert state.resolved_instrument["minimum_notional"] == "10"
    assert state.resolved_instrument["price"] == "666"

    assert "contract_size" not in state.resolved_instrument

    wizard._call_resolve_instrument.assert_called_once_with(
        "nado", "test", "ZEC-PERP"
    )

    wizard._commit_native_symbol.assert_called_once_with(
        (1,), "ZEC-PERP"
    )


def test_previous_plan_invalidated(picker, context):
    wizard, state, _ = context

    picker(wizard, (1,), 0)

    assert "confirmed_plan" not in state.ladder
    assert "plan" not in state.ladder


def test_catalog_only_instrument(picker, context):
    wizard, state, _ = context

    wizard._instrument_lookup_capabilities.return_value = (
        {"list_instruments"},
        None,
    )

    picker(wizard, (1,), 0)

    assert state.resolved_instrument["symbol"] == "ZEC-PERP"
    assert "minimum_notional" not in state.resolved_instrument
    assert "contract_size" not in state.resolved_instrument

    wizard._call_resolve_instrument.assert_not_called()


@pytest.mark.parametrize("failure", ["unavailable", "wrong_symbol"])
def test_failed_resolution_blocks_continuation(
    picker, context, failure
):
    wizard, state, _ = context

    if failure == "unavailable":
        wizard._call_resolve_instrument.return_value = (
            SimpleNamespace(success=False)
        )
    else:
        wizard._extract_resolved_native.return_value = "BTC-PERP"

    screen = picker(wizard, (1,), 0)

    assert "Unable to retrieve" in screen.text

    wizard._commit_native_symbol.assert_not_called()
    wizard._continue_after_symbol.assert_not_called()


def test_mt5_specialized_metadata_preserved(picker, context):
    wizard, state, _ = context

    wizard._is_mt5.return_value = True
    state.exchange = "mt5"

    state.instrument_candidates[0].update({
        "contract_size": "10",
        "volume_step": "0.01",
        "tick_size": "0.001",
        "bid": "665",
        "ask": "666",
    })

    picker(wizard, (1,), 0)

    assert state.ladder["contract_size"] == "10"
    assert state.ladder["volume_step"] == "0.01"
    assert state.ladder["tick_size"] == "0.001"

    wizard._call_resolve_instrument.assert_not_called()
