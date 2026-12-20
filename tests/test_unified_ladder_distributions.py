import ast
import inspect
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from plugins.trade import wizard as W
from plugins.trade import tradespot_wizard as S

from plugins.trade.ladder_math import (
    LADDER_DISTRIBUTIONS,
    LADDER_DISTRIBUTION_IDS,
    ladder_distribution_label,
    ladder_distribution_description,
)

from plugins.trade.wizard import (
    LADDER_DISTRIBUTION_BUTTONS,
    parse_distribution_callback,
)

from plugins.trade.ladder_math import (
    ladder_distribution_weights,
    allocate_ladder_sizes,
    ladder_shape_valid,
)


D = Decimal

DISTRIBUTIONS = [
    ("uniform", "Uniform"),
    ("half_gaussian", "Half Gaussian"),
    ("gaussian", "Full Gaussian"),
]


def find_method(module, name):
    candidates = []

    for obj in vars(module).values():
        if not inspect.isclass(obj):
            continue

        if obj.__module__ != module.__name__:
            continue

        if name in obj.__dict__:
            candidates.append(obj.__dict__[name])

    assert len(candidates) == 1, (
        module.__name__, name, candidates
    )

    return candidates[0]


def method_source(module, name):
    return inspect.getsource(
        find_method(module, name)
    )


def test_canonical_distribution_ids():
    assert LADDER_DISTRIBUTION_IDS == {
        "uniform",
        "half_gaussian",
        "gaussian",
    }

    assert tuple(DISTRIBUTIONS) == LADDER_DISTRIBUTIONS


def test_canonical_menu_order():
    assert LADDER_DISTRIBUTION_BUTTONS == (
        ("Uniform", "distribution:uniform"),
        ("Half Gaussian", "distribution:half_gaussian"),
        ("Full Gaussian", "distribution:gaussian"),
    )


@pytest.mark.parametrize(
    "identifier,label",
    DISTRIBUTIONS,
)
def test_valid_callbacks(identifier, label):
    assert parse_distribution_callback(
        f"distribution:{identifier}"
    ) == identifier

    assert ladder_distribution_label(identifier) == label


@pytest.mark.parametrize("callback", [
    None,
    "",
    123,
    "uniform",
    "distribution:",
    "distribution:unknown",
    "distribution:full_gaussian",
    "distribution:Gaussian",
    "distribution:gaussian ",
    "distribution:gaussian:extra",
    "distribution:uniform:extra",
    "back",
    "exit",
    "confirm",
])
def test_invalid_callbacks(callback):
    assert parse_distribution_callback(callback) is None


@pytest.mark.parametrize(
    "identifier,label",
    DISTRIBUTIONS,
)
def test_display_labels(identifier, label):
    assert ladder_distribution_label(identifier) == label
    assert ladder_distribution_label(
        identifier.upper()
    ) == label


def test_unknown_label_not_mislabeled_uniform():
    assert ladder_distribution_label(
        "unsupported"
    ) == "unsupported"

    assert ladder_distribution_label(
        None
    ) == "Not selected"


def test_uniform_description():
    description = ladder_distribution_description(
        "uniform"
    )

    assert description == (
        "Equal target size across all orders",
    )

    assert not any(
        "Largest size near End" in line
        for line in description
    )


def test_half_gaussian_description():
    description = ladder_distribution_description(
        "half_gaussian"
    )

    assert "Smallest size near Start" in description
    assert "Largest size near End" in description
    assert "Fixed sigma = 1" in description


def test_full_gaussian_description():
    description = ladder_distribution_description(
        "gaussian"
    )

    assert "Smallest sizes near Start and End" in description
    assert "Largest sizes near the middle" in description
    assert "Fixed sigma = 1" in description


def test_unknown_description():
    assert ladder_distribution_description(
        "unknown"
    ) == ()


def test_both_wizards_share_definitions():
    assert (
        W.LADDER_DISTRIBUTION_BUTTONS
        is S.LADDER_DISTRIBUTION_BUTTONS
        is LADDER_DISTRIBUTION_BUTTONS
    )

    assert (
        W.parse_distribution_callback
        is S.parse_distribution_callback
        is parse_distribution_callback
    )

    assert (
        W.ladder_distribution_label
        is S.ladder_distribution_label
        is ladder_distribution_label
    )


def test_perpetual_menu_renders_all_distributions():
    state = SimpleNamespace(ladder_input_guidance={},
        ladder={},
    )

    wizard = SimpleNamespace(
        _state_for=Mock(return_value=state),
    )

    render = find_method(W, "_render_ladder")

    screen = render(wizard, ("offline",))

    assert state.state == "ladder"
    assert state.flow == "ladder"

    rendered = repr(screen)

    for identifier, label in DISTRIBUTIONS:
        assert f"distribution:{identifier}" in rendered
        assert label in rendered


def test_spot_menu_renders_all_distributions():
    state = SimpleNamespace()

    wizard = SimpleNamespace(
        _state_for=Mock(return_value=state),
        _selected_pair_name=Mock(return_value="SOL/USDC"),
    )

    render = find_method(
        S,
        "_render_ladder_distribution",
    )

    screen = render(wizard, ("offline",))

    assert state.state == "ladder_distribution"

    rendered = repr(screen)

    for identifier, label in DISTRIBUTIONS:
        assert f"distribution:{identifier}" in rendered
        assert label in rendered


@pytest.mark.parametrize(
    "identifier,label",
    DISTRIBUTIONS,
)
def test_perpetual_callback_preserves_identifier(
    identifier, label
):
    state = SimpleNamespace(ladder={})

    next_screen = object()

    wizard = SimpleNamespace(
        _state_for=Mock(return_value=state),
        _render_ladder_symbol=Mock(
            return_value=next_screen
        ),
        _render_ladder=Mock(),
    )

    handler = find_method(W, "_handle_ladder")

    result = handler(
        wizard,
        ("offline",),
        f"distribution:{identifier}",
    )

    assert result is next_screen
    assert state.ladder["distribution"] == identifier

    wizard._render_ladder_symbol.assert_called_once_with(
        ("offline",)
    )

    wizard._render_ladder.assert_not_called()


def test_perpetual_invalid_callback_does_not_advance():
    state = SimpleNamespace(ladder={})

    wizard = SimpleNamespace(
        _state_for=Mock(return_value=state),
        _render_ladder_symbol=Mock(),
        _render_ladder=Mock(),
    )

    handler = find_method(W, "_handle_ladder")

    handler(
        wizard,
        ("offline",),
        "distribution:unknown",
    )

    assert "distribution" not in state.ladder

    wizard._render_ladder_symbol.assert_not_called()
    wizard._render_ladder.assert_called_once()


def test_spot_callback_uses_canonical_parser():
    source = method_source(S, "handle_callback")

    assert "parse_distribution_callback(suffix)" in source
    assert "state.ladder_distribution = distribution" in source
    assert "return self._render_ladder_preview(chat_key)" in source


def test_perpetual_confirmation_uses_correct_labels():
    source = method_source(
        W, "_render_ladder_confirm"
    )

    assert "ladder_distribution_label(distribution)" in source
    assert "ladder_distribution_description(distribution)" in source
    assert "Smallest size near Start" not in source
    assert "Largest size near End" not in source


@pytest.mark.parametrize("method", [
    "_render_ladder_plan_error",
    "_render_ladder_preview",
    "_render_ladder_edit_screen",
])
def test_spot_screen_uses_shared_labels(method):
    source = method_source(S, method)

    assert "ladder_distribution_label(" in source

    assert '"Half-Gaussian" if' not in source
    assert "'Half-Gaussian' if" not in source


@pytest.mark.parametrize("count", [1, 2, 10, 50, 100])
@pytest.mark.parametrize(
    "identifier,label",
    DISTRIBUTIONS,
)
def test_all_menu_distributions_supported_by_math(
    count, identifier, label
):
    weights = ladder_distribution_weights(
        count,
        identifier,
    )

    assert len(weights) == count
    assert all(w > 0 for w in weights)


@pytest.mark.parametrize("count", [1, 2, 10, 50, 100])
@pytest.mark.parametrize(
    "identifier,label",
    DISTRIBUTIONS,
)
def test_all_menu_distributions_allocate_correctly(
    count, identifier, label
):
    sizes, submitted = allocate_ladder_sizes(
        total_volume=D("1000.0009"),
        order_count=count,
        increment=D("0.001"),
        distribution=identifier,
    )

    assert len(sizes) == count
    assert sum(sizes) == submitted
    assert submitted == D("1000")
    assert all(size > 0 for size in sizes)

    units = [
        int(size / D("0.001"))
        for size in sizes
    ]

    assert ladder_shape_valid(units, identifier)


def test_uniform_weights_equal():
    weights = ladder_distribution_weights(
        101,
        "uniform",
    )

    assert len(set(weights)) == 1


def test_half_gaussian_weights_increase():
    weights = ladder_distribution_weights(
        101,
        "half_gaussian",
    )

    assert weights == sorted(weights)
    assert weights[-1] > weights[0]


def test_full_gaussian_weights_peak_in_middle():
    weights = ladder_distribution_weights(
        101,
        "gaussian",
    )

    assert weights[50] == max(weights)

    assert weights[50] > weights[0]
    assert weights[50] > weights[-1]

    for i in range(50):
        assert abs(
            weights[i] - weights[-1-i]
        ) < D("0.000000000001")


def test_distribution_registry_has_single_source():
    from plugins.trade import ladder_math as M

    assert M.LADDER_DISTRIBUTION_IDS == frozenset(
        M._VALID_DISTRIBUTIONS
    )

    assert set(M.LADDER_DISTRIBUTION_LABELS) == (
        M.LADDER_DISTRIBUTION_IDS
    )

    assert dict(M.LADDER_DISTRIBUTIONS) == (
        M.LADDER_DISTRIBUTION_LABELS
    )


def test_no_separate_distribution_module():
    assert not Path(
        "plugins/trade/ladder_distributions.py"
    ).exists()


def test_math_has_no_telegram_distribution_callbacks():
    from plugins.trade import ladder_math as M

    assert not hasattr(
        M, "parse_distribution_callback"
    )

    assert not hasattr(
        M, "LADDER_DISTRIBUTION_BUTTONS"
    )

    source = inspect.getsource(M)

    assert "distribution:uniform" not in source
    assert "distribution:half_gaussian" not in source
    assert "distribution:gaussian" not in source


def test_existing_math_registry_accepts_every_menu_choice():
    from plugins.trade import ladder_math as M

    for identifier, label in M.LADDER_DISTRIBUTIONS:
        weights = M.ladder_distribution_weights(
            10, identifier
        )

        assert len(weights) == 10
        assert all(weight > 0 for weight in weights)



@pytest.mark.parametrize(
    "identifier,label",
    DISTRIBUTIONS,
)
def test_spot_plan_accepts_selected_distribution(
    identifier, label
):
    state = SimpleNamespace(
        ladder_distribution=identifier,
        ladder_total_qty="100",
        ladder_order_count=1,
    )

    wizard = SimpleNamespace(
        _ladder_request_values=Mock(
            return_value=(D("100"), 1)
        ),
    )

    plan = {
        "distribution": identifier,
        "children": [
            {"price": "100", "size": "1"},
        ],
    }

    validate = find_method(S, "_ladder_plan_error")

    assert validate(wizard, state, plan) is None


@pytest.mark.parametrize(
    "selected",
    ["uniform", "half_gaussian", "gaussian"],
)
@pytest.mark.parametrize(
    "planned",
    [
        "uniform",
        "half_gaussian",
        "gaussian",
        None,
        "",
        "unsupported",
    ],
)
def test_spot_plan_rejects_distribution_substitution(
    selected, planned
):
    state = SimpleNamespace(
        ladder_distribution=selected,
    )

    wizard = SimpleNamespace(
        _ladder_request_values=Mock(
            return_value=(D("100"), 1)
        ),
    )

    plan = {
        "distribution": planned,
        "children": [
            {"price": "100", "size": "1"},
        ],
    }

    validate = find_method(S, "_ladder_plan_error")

    error = validate(wizard, state, plan)

    if selected == planned:
        assert error is None
    else:
        assert error is not None
        assert "distribution mismatch" in error


@pytest.mark.parametrize(
    "identifier,label",
    DISTRIBUTIONS,
)
@pytest.mark.parametrize(
    "side,start,end",
    [
        ("buy", "100", "90"),
        ("sell", "90", "100"),
    ],
)
def test_perpetual_confirmation_and_execution(
    identifier, label, side, start, end
):
    state = SimpleNamespace(
        exchange="mexc",
        account="offline",
        symbol="SOL",
        state="ladder",
        ladder={
            "symbol": "SOL",
            "side": side,
            "distribution": identifier,
            "order_count": "10",
            "total_volume": "100",
            "start_price": start,
            "end_price": end,
        },
    )

    response = SimpleNamespace(
        success=True,
        exchange="mexc",
        data={
            "requested": 10,
            "succeeded": 10,
            "failed": 0,
        },
        ladder=None,
        error=None,
    )

    desk = Mock()
    desk.execute.return_value = response

    wizard = SimpleNamespace(
        _state_for=Mock(return_value=state),
        _is_mt5=Mock(return_value=False),
        _uses_agent_ladder_planning=Mock(return_value=False),
        _desk=desk,
    )

    render = find_method(
        W, "_render_ladder_confirm"
    )

    screen = render(wizard, ("offline",))

    assert f"Distribution: {label}" in screen.text

    for line in ladder_distribution_description(
        identifier
    ):
        assert line in screen.text

    assert state.state == "ladder_confirm"

    desk.execute.assert_not_called()

    confirm = find_method(
        W, "_handle_ladder_confirm"
    )

    result = confirm(
        wizard,
        ("offline",),
        "confirm",
    )

    desk.execute.assert_called_once()

    request = desk.execute.call_args.args[0]

    assert request["operation"] == "ladder"
    assert request["distribution"] == identifier
    assert request["side"] == side
    assert request["start_price"] == start
    assert request["end_price"] == end
    assert request["order_count"] == "10"
    assert request["total_volume"] == "100"
    assert request["dry_run"] is False
    assert request["execution_id"]

    assert state.state == "ladder_result"
    assert result.state == "ladder_result"


@pytest.mark.parametrize(
    "identifier,label",
    DISTRIBUTIONS,
)
@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_spot_planner_receives_exact_distribution(
    identifier, label, side
):
    state = SimpleNamespace(
        exchange="hyperliquid_spot",
        account="offline",
        ladder_side=side,
        ladder_distribution=identifier,
        ladder_total_qty="100",
        ladder_start_price=(
            "100" if side == "BUY" else "90"
        ),
        ladder_end_price=(
            "90" if side == "BUY" else "100"
        ),
        ladder_order_count=10,
        selected_instrument={
            "symbol": "SOL/USDC",
        },
    )

    expected_plan = {
        "distribution": identifier,
        "children": [],
    }

    desk = Mock()

    desk.plan_ladder.return_value = SimpleNamespace(
        success=True,
        data={"plan": expected_plan},
    )

    wizard = SimpleNamespace(_desk=desk)

    compute = find_method(
        S, "_compute_ladder_plan"
    )

    result = compute(wizard, state)

    assert result is expected_plan

    desk.plan_ladder.assert_called_once()

    request = desk.plan_ladder.call_args.args[0]

    assert request["distribution"] == identifier
    assert request["side"] == side
    assert request["order_count"] == 10

    if side == "BUY":
        assert request["total_quote_budget"] == D("100")
        assert request["total_volume"] is None
    else:
        assert request["total_volume"] == D("100")
        assert request["total_quote_budget"] is None

    desk.execute.assert_not_called()
