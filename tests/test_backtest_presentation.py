"""Portable GoldenFib presentation regression contracts."""

import ast
import inspect
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from plugins.backtest import historical
from plugins.backtest import presentation as p
from plugins.backtest.execution import (
    BacktestRequest,
    execute_backtest,
)


START = 1735689600000
END = START + 86400000

ROOT = Path(__file__).resolve().parents[1]


def synthetic_rows():
    rows = []

    for index in range(1440):
        price = Decimal("93576") + Decimal(index % 30)

        timestamp = START + index * 60000

        rows.append([
            timestamp,
            str(price),
            str(price + 2),
            str(price - 2),
            str(price + 1),
            "10",
            timestamp + 59999,
            str(price * 10),
            10,
            "6",
            str(price * 6),
            "0",
        ])

    return rows


@pytest.fixture
def offline_history(monkeypatch):
    def fetch(*args, **kwargs):
        return synthetic_rows()

    monkeypatch.setattr(
        historical, "fetch_binance", fetch
    )

    monkeypatch.setattr(
        historical, "fetch_dukascopy", fetch
    )


def make_request(
    *,
    provider="binance",
    market="spot",
    side="BOTH",
    price_side="bid",
):
    return BacktestRequest(
        provider=provider,
        symbol=(
            "XAUUSD"
            if provider == "dukascopy"
            else "BTCUSDT"
        ),
        market=market,
        price_side=price_side,
        side=side,
        percentage=Decimal("0.1"),
        start_ms=START,
        end_ms=END,
        aggressor_source="candle",
    )


@pytest.mark.parametrize("name", [
    "_fmt",
    "_aggressor_vwap_label",
    "_aggressor_side_vwap",
    "_aggressor_summary_line",
    "_aggressor_summary_lines",
    "_aggressor_summary_lines_v2",
    "_step_delta_color",
])
def test_original_helper_parity(name):
    source = (
        ROOT
        / "archive/research/backtest_wizard.py.disabled"
    ).read_text()

    original = {
        node.name: node
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef)
    }

    actual = ast.parse(
        inspect.getsource(getattr(p, name))
    ).body[0]

    assert ast.dump(actual) == ast.dump(original[name])


@pytest.mark.parametrize("value", [
    None,
    float("nan"),
    float("inf"),
    float("-inf"),
    "invalid",
])
def test_missing_numeric_values(value):
    assert p._display_number(value) == "nan"
    assert p._history_value(value) == "nan"


def test_original_numeric_formatting():
    assert p._display_number(93576) == "93,576.00"
    assert p._fmt_delta(0.031055) == "+0.0311"
    assert p._history_value(0.031055) == "0.0311"


@pytest.mark.parametrize("market", ["spot", "futures"])
@pytest.mark.parametrize("side", ["BUY", "SELL", "BOTH"])
def test_binance_report(
    offline_history, market, side
):
    result = execute_backtest(
        make_request(market=market, side=side)
    )

    report = p.format_backtest(result)

    assert report == p.format_backtest(result)

    assert f"BTCUSDT {market}" in report
    assert "Source: Binance" in report
    assert "Percentage: 0.1" in report
    assert "Candles: 1,440" in report
    assert "Timeframe: 1m" in report

    assert "2025-01-01T00:00:00Z" in report
    assert "2025-01-02T00:00:00Z" in report

    assert "/root/" not in report
    assert str(ROOT) not in report

    expected = (
        {"BUY", "SELL"}
        if side == "BOTH"
        else {side}
    )

    actual = {
        direction
        for direction in ("BUY", "SELL")
        if f"{direction} ladder" in report
    }

    assert actual == expected

    for side_result in result.sides:
        text = p.format_side(result, side_result)

        state = side_result.replay.engine.state

        assert (
            "TP/P(n-1): "
            + p._display_number(state.shared_tp)
        ) in text

        assert "Ladder POC:" in text
        assert "Ladder Value Area:" in text
        assert "Step POC:" in text

        assert "candle-derived" in text.lower()


@pytest.mark.parametrize("price_side", ["bid", "ask"])
def test_dukascopy_report(
    offline_history, price_side
):
    result = execute_backtest(
        make_request(
            provider="dukascopy",
            price_side=price_side,
        )
    )

    report = p.format_backtest(result)

    assert "Source: Dukascopy" in report
    assert f"{price_side.title()} prices" in report
    assert "aggressive-flow metrics unavailable" in report

    assert "Ladder VWAP:" in report
    assert "Step VWAP:" in report

    assert "BUY ladder" in report
    assert "SELL ladder" in report

    assert "AGGRESSIVE FLOW (" not in report
    assert "Per-step aggressive-flow history" not in report


def test_step_zero_shared_tp(offline_history):
    result = execute_backtest(make_request())

    for side_result in result.sides:
        state = side_result.replay.engine.state

        assert side_result.replay.state_payload["n"] == 0

        assert state.shared_tp != state.p0

        text = p.format_side(result, side_result)

        assert (
            "TP/P(n-1): "
            + p._display_number(state.shared_tp)
        ) in text


def test_complete_history_not_truncated(offline_history):
    result = execute_backtest(
        make_request(side="BUY")
    )

    original = result.sides[0]

    flow = dict(original.aggressive_flow)

    flow["per_step"] = {
        index: {
            "ladder_buy_vwap": 93576 + index,
            "ladder_sell_vwap": 93575 + index,
            "ladder_delta_ratio": 0.1,
            "buy_vwap": 93576 + index,
            "sell_vwap": 93575 + index,
            "delta_ratio": 0.2,
        }
        for index in reversed(range(41))
    }

    side_result = replace(
        original,
        aggressive_flow=flow,
    )

    text = p.format_side(result, side_result)

    history = [
        line
        for line in text.splitlines()
        if line.startswith("P")
        and line[1:2].isdigit()
        and "|" in line
    ]

    assert len(history) == 41

    for index, line in enumerate(history):
        assert line.startswith(f"P{index:<3}|")


def test_empty_result_rejected(offline_history):
    result = execute_backtest(make_request())

    empty = replace(result, sides=())

    with pytest.raises(
        ValueError,
        match="BACKTEST_RESULT_HAS_NO_SIDES",
    ):
        p.format_backtest(empty)


def test_presentation_import_isolation():
    source = inspect.getsource(p)

    tree = ast.parse(source)

    modules = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(
                alias.name for alias in node.names
            )

        elif isinstance(node, ast.ImportFrom):
            modules.append(node.module or "")

    forbidden = (
        "plugins.trade",
        "sqlite3",
        "PIL",
        "requests",
        "urllib",
        "httpx",
    )

    for module in modules:
        assert not any(
            module == name
            or module.startswith(name + ".")
            for name in forbidden
        )


# Intentional portability correction:
# the original formatters accepted positive and negative
# infinity. Preserve finite output but reject nonfinite
# and malformed values.


@pytest.mark.parametrize("formatter", [
    p._fmt_metric,
    p._fmt_delta,
])
@pytest.mark.parametrize("value", [
    None,
    float("nan"),
    float("inf"),
    float("-inf"),
    "nan",
    "inf",
    "-inf",
    "invalid",
    10 ** 400,
])
def test_optional_formatters_reject_nonfinite(
    formatter, value
):
    assert formatter(value) == "nan"


@pytest.mark.parametrize("value,metric,delta", [
    (0, "0.00", "+0.0000"),
    (1.25, "1.25", "+1.2500"),
    (-1.25, "-1.25", "-1.2500"),
    (93576, "93,576.00", "+93576.0000"),
    ("0.031055", "0.03", "+0.0311"),
])
def test_finite_formatter_compatibility(
    value, metric, delta
):
    assert p._fmt_metric(value) == metric
    assert p._fmt_delta(value) == delta


@pytest.mark.parametrize("ratio", [
    None,
    float("nan"),
    -1.0,
    -0.5,
    -0.1,
    -0.01,
    0.0,
    0.01,
    0.031055,
    0.1,
    0.5,
    1.0,
])
def test_original_delta_colors(ratio):
    color = p._step_delta_color(ratio)
    assert isinstance(color, str)
    assert color
