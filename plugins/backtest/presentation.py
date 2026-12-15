"""Portable GoldenFib result presentation.

Formatting only. This module does not acquire historical data,
open caches, execute a replay, or interact with trading venues.

Formatting helpers are preserved from the archived original
backtest wizard.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List


class Side(str, Enum):
    """Presentation-local direction labels."""

    BUY = "BUY"
    SELL = "SELL"



def _fmt(x: float) -> str:
    return f"{x:,.2f}"

def _fmt_metric(value: float | None) -> str:
    """Format finite metrics; unavailable values are nan."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "nan"
    return _fmt(number) if math.isfinite(number) else "nan"

def _fmt_delta(value: float | None) -> str:
    """Preserve signed delta formatting for finite values."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "nan"
    return f"{number:+.4f}" if math.isfinite(number) else "nan"

def _aggressor_vwap_label(side: Side, prefix: str) -> str:
    return f"{prefix}-B-VWAP" if side is Side.SELL else f"{prefix}-S-VWAP"

def _aggressor_side_vwap(side: Side, metrics: Dict[str, Any]) -> float | None:
    return metrics.get("buy_vwap") if side is Side.SELL else metrics.get("sell_vwap")

def _aggressor_summary_line(side: Side, prefix: str, metrics: Dict[str, Any]) -> str:
    label = _aggressor_vwap_label(side, prefix)
    status = metrics.get("status")
    if status and status != "COMPLETE":
        return f"{label}: unavailable ({status})"
    return f"{label}: {_fmt_metric(_aggressor_side_vwap(side, metrics))}"

def _aggressor_summary_lines(side: Side, ladder_window: Dict[str, Any], step_window: Dict[str, Any], ladder_aggressor: Dict[str, Any], step_aggressor: Dict[str, Any]) -> List[str]:
    step_status = step_aggressor.get("status")
    if step_status and step_status != "COMPLETE":
        step_delta = f"Step Delta Ratio: unavailable ({step_status})"
    else:
        step_delta = f"Step Delta Ratio: {_fmt_delta(step_aggressor.get('delta_ratio'))}"
    return [
        f"Ladder VWAP: {_fmt_metric(ladder_window.get('all_vwap'))}",
        _aggressor_summary_line(side, "L", ladder_aggressor),
        f"Step VWAP: {_fmt_metric(step_window.get('all_vwap'))}",
        _aggressor_summary_line(side, "S", step_aggressor),
        step_delta,
    ]

def _aggressor_summary_lines_v2(
    *,
    ladder: Dict[str, Any],
    step: Dict[str, Any],
    side: Side,
    metric_source: str = "candle",
) -> List[str]:
    """Canonical /backtest aggressive-flow summary lines (File 2 §7).

    Labels are absolute market-aggressor labels and NEVER invert with
    GoldenFibo direction (File 2 §11).
    """
    def _line(label: str, m: Dict[str, Any], key: str) -> str:
        status = m.get("status")
        if status and status != "COMPLETE":
            return f"{label}: unavailable ({status})"
        v = m.get(key)
        if v is None:
            return f"{label}: nan"
        return f"{label}: {_fmt(float(v))}"

    def _ratio_line(label: str, m: Dict[str, Any]) -> str:
        status = m.get("status")
        if status and status != "COMPLETE":
            return f"{label}: unavailable ({status})"
        v = m.get("delta_ratio")
        if v is None:
            return f"{label}: nan"
        return f"{label}: {_fmt_delta(v)}"

    source_label = (
        "exact trade-level AggTrade data"
        if metric_source == "aggtrade"
        else "candle-derived OHLCV estimate; not exact trade-level data"
    )
    lines = [
        "",
        f"AGGRESSIVE FLOW ({source_label})",
        "",
        "Whole Ladder (P0 -> now)",
        _line("  Buy VWAP", ladder, "buy_vwap"),
        _line("  Sell VWAP", ladder, "sell_vwap"),
        f"  Buy Vol:     {_fmt_metric(ladder.get('buy_base'))}",
        f"  Sell Vol:    {_fmt_metric(ladder.get('sell_base'))}",
        f"  Delta:       {_fmt_metric(ladder.get('delta'))}",
        _ratio_line("  Delta Ratio", ladder),
        "",
        "Current Step",
        _line("  Buy VWAP", step, "buy_vwap"),
        _line("  Sell VWAP", step, "sell_vwap"),
        f"  Buy Vol:     {_fmt_metric(step.get('buy_base'))}",
        f"  Sell Vol:    {_fmt_metric(step.get('sell_base'))}",
        f"  Delta:       {_fmt_metric(step.get('delta'))}",
        _ratio_line("  Delta Ratio", step),
    ]
    return lines

# Original aggressive-flow chart colors.
DARKBLUE = '#004c99'
DARKRED = '#990000'
LIGHTBLUE = '#7ec8ff'
LIGHTRED = '#ff9a9a'


def _step_delta_color(delta_ratio: float | None) -> str:
    if delta_ratio is None:
        return "#666666"
    d = float(delta_ratio)
    if d >= 0.5:
        return DARKBLUE
    if d > 0:
        return LIGHTBLUE
    if d <= -0.5:
        return DARKRED
    if d < 0:
        return LIGHTRED
    return "#666666"


def _utc_iso(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(
        int(timestamp_ms) / 1000,
        tz=timezone.utc,
    ).isoformat().replace("+00:00", "Z")


def _display_number(value: Any) -> str:
    """Format a finite value without inventing missing metrics."""
    if value is None:
        return "nan"

    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "nan"

    if not math.isfinite(number):
        return "nan"

    return _fmt(number)


def _history_value(value: Any) -> str:
    if value is None:
        return "nan"

    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "nan"

    if not math.isfinite(number):
        return "nan"

    return (
        f"{number:,.2f}"
        if abs(number) >= 1
        else f"{number:.4f}"
    )


def _market_label(request) -> str:
    if request.provider == "dukascopy":
        return f"{request.price_side.title()} prices"

    return request.market


def _provider_label(request) -> str:
    if request.provider == "dukascopy":
        return "Dukascopy"

    return "Binance"


def _side_value(side_result) -> Side:
    return Side(side_result.side)


def format_header(result) -> str:
    """Format request metadata and the actual replay interval."""
    request = result.request

    if not result.sides:
        raise ValueError("BACKTEST_RESULT_HAS_NO_SIDES")

    replay = result.sides[0].replay

    if not replay.klines:
        raise ValueError("BACKTEST_RESULT_HAS_NO_CANDLES")

    start = _utc_iso(replay.klines[0][0])
    last = _utc_iso(replay.klines[-1][0])

    lines = [
        (
            f"Backtest complete: {request.symbol} "
            f"{_market_label(request)}"
        ),
        f"Source: {_provider_label(request)}",
        f"Percentage: {request.percentage:g}",
        f"Requested start (UTC): {_utc_iso(request.start_ms)}",
        (
            "Effective replay end (exclusive, UTC): "
            f"{_utc_iso(request.end_ms)}"
        ),
        f"Data: {start} → {last}",
        f"Candles: {result.candle_count:,}",
        "Timeframe: 1m",
    ]

    return "\n".join(lines)


def format_side(result, side_result) -> str:
    """Restore the original ladder summary from completed results."""
    request = result.request
    replay = side_result.replay
    side = _side_value(side_result)

    payload = replay.state_payload
    state = replay.engine.state
    metrics = replay.metric_display

    if not replay.klines:
        raise ValueError("BACKTEST_RESULT_HAS_NO_CANDLES")

    flow = side_result.aggressive_flow

    ladder_aggressor = flow.get("ladder") or {}
    step_aggressor = flow.get("step") or {}
    per_step = flow.get("per_step") or {}

    n = int(payload.get("n") or 0)

    p0 = state.p0
    pn = state.current_p()
    tp = state.shared_tp
    pn1 = state.next_p()
    pn2 = state.further_p()

    ladder_window = {
        "all_vwap": metrics.ladder_vwap,
    }

    step_window = {
        "all_vwap": metrics.step_vwap,
    }

    last = replay.klines[-1][4]

    lines = [
        f"{side.value} ladder",
        (
            f"Cycle: {payload.get('cycle_id')}  "
            f"Completed: {payload.get('closed_count')}"
        ),
        f"P0: {_display_number(p0)}",
        f"Current step: P{n} = {_display_number(pn)}",
        f"TP/P(n-1): {_display_number(tp)}",
        f"Next P{n+1}: {_display_number(pn1)}",
        f"P{n+2}: {_display_number(pn2)}",
    ]

    if request.provider == "dukascopy":
        lines.append(
            "Dukascopy volume only; Binance taker-buy "
            "aggressive-flow metrics unavailable."
        )

        lines.extend([
            (
                "Ladder VWAP: "
                f"{_display_number(metrics.ladder_vwap)}"
            ),
            (
                "Step VWAP: "
                f"{_display_number(metrics.step_vwap)}"
            ),
        ])
    else:
        lines.extend(
            _aggressor_summary_lines(
                side,
                ladder_window,
                step_window,
                ladder_aggressor,
                step_aggressor,
            )
        )

        lines.extend(
            _aggressor_summary_lines_v2(
                ladder=ladder_aggressor,
                step=step_aggressor,
                side=side,
                metric_source=request.aggressor_source,
            )
        )

    lines.extend([
        (
            "Ladder POC: "
            f"{_display_number(metrics.ladder_poc)}"
        ),
        (
            "Ladder Value Area: "
            f"{_display_number(metrics.ladder_val)}"
            " → "
            f"{_display_number(metrics.ladder_vah)}"
        ),
        (
            "Step POC: "
            f"{_display_number(metrics.step_poc)}"
        ),
        f"Last close: {_display_number(last)}",
    ])

    if request.provider == "dukascopy":
        return "\n".join(lines)

    history_source = (
        "candle-derived "
        if request.aggressor_source == "candle"
        else ""
    )

    lines.extend([
        "",
        (
            f"Per-step {history_source}aggressive-flow "
            "history (L = ladder cumulative, S = step window):"
        ),
    ])

    if not per_step:
        lines.append(
            f"Unavailable ({flow.get('status') or 'EMPTY'})"
        )

        return "\n".join(lines)

    lines.append(
        "Step | L-BVWAP     | L-SVWAP     | "
        "L-ΔR     | S-BVWAP     | S-SVWAP     | S-ΔR"
    )

    for key in sorted(per_step, key=int):
        index = int(key)
        row = per_step[key]

        lines.append(
            f"P{index:<3}| "
            f"{_history_value(row.get('ladder_buy_vwap')):>11} | "
            f"{_history_value(row.get('ladder_sell_vwap')):>11} | "
            f"{_history_value(row.get('ladder_delta_ratio')):>8} | "
            f"{_history_value(row.get('buy_vwap')):>11} | "
            f"{_history_value(row.get('sell_vwap')):>11} | "
            f"{_history_value(row.get('delta_ratio')):>8}"
        )

    return "\n".join(lines)


def format_backtest(result) -> str:
    """Return a complete frontend-independent text report."""
    parts = [format_header(result)]

    parts.extend(
        format_side(result, side_result)
        for side_result in result.sides
    )

    return "\n\n".join(parts)
