"""Portable GoldenFib chart rendering.

Original chart layout adapted from the archived backtest wizard.
Renderers return bytes and do not write files or execute backtests.
Pillow is imported only when JPEG rendering is requested.
"""

from __future__ import annotations

import logging
import math

from .presentation import Side

logger = logging.getLogger(__name__)


def _numeric(value):
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return float("nan")


def _finite(value):
    return math.isfinite(_numeric(value))


def render_chart(result, side_result, *, image_format="jpeg"):
    """Render a completed canonical backtest without replay or I/O.

    JPEG and SVG share one portable chart layout.

    Returns image bytes. Storage and transport are caller concerns.
    """
    import math

    if image_format not in {"jpeg", "svg"}:
        raise ValueError("UNSUPPORTED_CHART_FORMAT")

    if not any(item is side_result for item in result.sides):
        raise ValueError("CHART_SIDE_NOT_IN_RESULT")

    request = result.request
    replay = side_result.replay
    state = replay.engine.state
    payload = replay.state_payload
    metrics = replay.metric_display

    if not replay.klines:
        raise ValueError("CHART_RESULT_HAS_NO_CANDLES")

    side = Side(str(side_result.side).upper())

    def required_number(value, name):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(
                f"INVALID_CHART_NUMBER:{name}"
            ) from None

        if not math.isfinite(number):
            raise ValueError(
                f"INVALID_CHART_NUMBER:{name}"
            )

        return number

    def optional_number(value):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None

        return number if math.isfinite(number) else None

    n = payload["n"]

    if type(n) is not int or n < 0:
        raise ValueError("INVALID_CHART_STEP")

    levels = []

    for item in payload["levels"]:
        index = item["step"]

        if type(index) is not int or index < 0:
            raise ValueError("INVALID_CHART_LEVEL_INDEX")

        if item["id"] != f"P{index}":
            raise ValueError("INVALID_CHART_LEVEL_ID")

        price = required_number(
            item["price"],
            item["id"],
        )

        levels.append({
            "level": item["id"],
            "price": price,
            "role": item.get("kind") or "",
            "_index": index,
        })

    levels.sort(key=lambda item: item["_index"])

    if not levels:
        raise ValueError("CHART_RESULT_HAS_NO_LEVELS")

    if [item["_index"] for item in levels] != list(
        range(len(levels))
    ):
        raise ValueError("NONCONTIGUOUS_CHART_LEVELS")

    if n >= len(levels):
        raise ValueError("CHART_ACTIVE_STEP_NOT_FOUND")

    for item in levels:
        item.pop("_index")

    current = required_number(
        replay.klines[-1][4],
        "last_close",
    )

    shared_tp = required_number(
        state.shared_tp,
        "shared_tp",
    )

    ladder_vwap = optional_number(metrics.ladder_vwap)
    step_vwap = optional_number(metrics.step_vwap)
    ladder_poc = optional_number(metrics.ladder_poc)
    step_poc = optional_number(metrics.step_poc)

    val = optional_number(metrics.ladder_val)
    vah = optional_number(metrics.ladder_vah)

    value_area = None

    if val is not None and vah is not None:
        if val <= vah:
            value_area = {
                "val": val,
                "vah": vah,
            }

    if request.provider == "dukascopy":
        market = (
            "Dukascopy "
            + request.price_side.upper()
        )
    else:
        market = request.market


    from datetime import datetime, timezone

    from .chart_layout import (
        build_chart_scene,
        flow_source_label,
        render_jpeg,
        render_svg,
    )

    provider = str(request.provider).lower()

    flow = side_result.aggressive_flow or {}

    if provider == "dukascopy":
        ladder_flow = {}
        step_flow = {}
        history = {}
        unavailable_reason = (
            "Aggressive-flow history unavailable for Dukascopy"
        )
    else:
        ladder_flow = flow.get("ladder") or {}
        step_flow = flow.get("step") or {}
        history = flow.get("per_step") or {}
        unavailable_reason = None

    flow_source = flow.get(
        "source",
        getattr(request, "aggressor_source", "unknown"),
    )

    flow_status = flow.get("status", "UNKNOWN")

    # Do not advertise verified trade-level coverage
    # when the result does not carry coverage evidence.
    if (
        provider == "binance"
        and flow_source == "aggtrade"
        and flow_status == "COMPLETE"
        and not (flow.get("coverage") or {}).get("covered")
    ):
        flow_status = "UNVERIFIED"

    source_label = flow_source_label(
        provider,
        flow_source,
        flow_status,
    )

    if provider == "binance":
        market_label = (
            "BINANCE " + str(request.market).upper()
        )
    else:
        market_label = (
            "DUKASCOPY " + str(request.price_side).upper()
        )

    def utc_minute(value):
        return datetime.fromtimestamp(
            int(value) / 1000,
            tz=timezone.utc,
        ).strftime("%Y-%m-%d %H:%M")

    period = (
        utc_minute(replay.klines[0][0])
        + " to "
        + utc_minute(replay.klines[-1][0])
        + " UTC"
    )

    scene = build_chart_scene(
        symbol=str(request.symbol),
        market=market_label,
        side=side.value,
        percentage=request.percentage,
        period=period,
        source_label=source_label,
        levels=levels,
        n=n,
        shared_tp=shared_tp,
        current=required_number(
            replay.klines[-1][4], "current"
        ),
        metrics={
            name: optional_number(
                getattr(metrics, name, None)
            )
            for name in (
                "ladder_vwap",
                "step_vwap",
                "ladder_poc",
                "step_poc",
            )
        },
        ladder_flow=ladder_flow,
        step_flow=step_flow,
        history=history,
        value_area=(
            (value_area["val"], value_area["vah"])
            if value_area is not None
            else None
        ),
        unavailable_reason=unavailable_reason,
    )

    rendered = (
        render_svg(scene)
        if image_format == "svg"
        else render_jpeg(scene)
    )

    if not isinstance(rendered, bytes) or not rendered:
        raise RuntimeError("CHART_RENDER_FAILED")

    if len(rendered) > 16 * 1024 * 1024:
        raise RuntimeError("CHART_ARTIFACT_TOO_LARGE")

    return rendered
