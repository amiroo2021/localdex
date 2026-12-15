"""Portable shared drawing primitives for GoldenFib charts.

The layout is independent of Pillow, storage, market data,
execution engines and trading adapters.
"""

from dataclasses import dataclass, field
from io import BytesIO
from math import isfinite
from xml.sax.saxutils import escape, quoteattr


@dataclass
class Scene:
    width: int
    height: int
    background: str = "#FFFFFF"
    commands: list = field(default_factory=list)

    def rect(
        self, x, y, w, h,
        fill, stroke=None,
    ):
        self.commands.append((
            "rect", x, y, w, h, fill, stroke,
        ))

    def line(
        self, x1, y1, x2, y2,
        color, width=1, dashed=False,
    ):
        self.commands.append((
            "line", x1, y1, x2, y2,
            color, width, dashed,
        ))

    def text(
        self, x, y, value,
        size=24, color="#172033",
        bold=False, anchor="start",
    ):
        if anchor not in {"start", "middle", "end"}:
            raise ValueError("INVALID_TEXT_ANCHOR")

        self.commands.append((
            "text", x, y, str(value),
            size, color, bold, anchor,
        ))


def price_text(value):
    if value is None:
        return "N/A"

    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        return "N/A"

    if not isfinite(value):
        return "N/A"

    if value == 0:
        return "0.00"

    if abs(value) >= 1:
        return f"{value:,.2f}"

    if abs(value) >= 0.0001:
        return f"{value:.6f}".rstrip("0")

    return f"{value:.8g}"


def price_scale(values, top, bottom, padding=0.06):
    values = tuple(float(v) for v in values)

    if not values or not all(map(isfinite, values)):
        raise ValueError("INVALID_PRICE_SCALE")

    if bottom <= top or padding < 0:
        raise ValueError("INVALID_SCALE_BOUNDS")

    low = min(values)
    high = max(values)

    span = high - low

    if span == 0:
        span = max(abs(high) * 0.01, 1e-8)

    low -= span * padding
    high += span * padding

    if high <= low:
        low -= span / 2
        high += span / 2

    def project(value):
        return top + (
            (high - float(value)) / (high - low)
        ) * (bottom - top)

    return project


def distribute_labels(positions, top, bottom, gap):
    """Preserve price ordering while separating label centers."""

    positions = [float(p) for p in positions]

    if not all(map(isfinite, positions)):
        raise ValueError("INVALID_LABEL_POSITION")

    if gap <= 0 or bottom < top:
        raise ValueError("INVALID_LABEL_BOUNDS")

    if not positions:
        return []

    if (len(positions) - 1) * gap > bottom - top:
        raise ValueError("INSUFFICIENT_LABEL_SPACE")

    order = sorted(
        range(len(positions)),
        key=lambda i: positions[i],
    )

    placed = []

    for index in order:
        target = min(
            bottom,
            max(top, positions[index]),
        )

        if placed:
            target = max(
                target,
                placed[-1] + gap,
            )

        placed.append(target)

    placed[-1] = min(placed[-1], bottom)

    for i in range(len(placed) - 2, -1, -1):
        placed[i] = min(
            placed[i],
            placed[i + 1] - gap,
        )

    result = [0.0] * len(positions)

    for index, position in zip(order, placed):
        result[index] = position

    return result


def render_svg(scene):
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{scene.width}" '
        f'height="{scene.height}" '
        f'viewBox="0 0 {scene.width} {scene.height}">',
        f'<rect width="100%" height="100%" '
        f'fill={quoteattr(scene.background)}/>',
    ]

    for command in scene.commands:
        kind, *args = command

        if kind == "rect":
            x, y, w, h, fill, stroke = args

            parts.append(
                f'<rect x="{x}" y="{y}" '
                f'width="{w}" height="{h}" '
                f'fill={quoteattr(fill)} '
                f'stroke={quoteattr(stroke or "none")}/>'
            )

        elif kind == "line":
            x1, y1, x2, y2, color, width, dashed = args

            dash = (
                ' stroke-dasharray="9 6"'
                if dashed else ""
            )

            parts.append(
                f'<line x1="{x1}" y1="{y1}" '
                f'x2="{x2}" y2="{y2}" '
                f'stroke={quoteattr(color)} '
                f'stroke-width="{width}"{dash}/>'
            )

        elif kind == "text":
            x, y, value, size, color, bold, anchor = args

            weight = "700" if bold else "400"

            parts.append(
                f'<text x="{x}" y="{y}" '
                f'font-family="DejaVu Sans, sans-serif" '
                f'font-size="{size}" '
                f'font-weight="{weight}" '
                f'text-anchor="{anchor}" '
                f'dominant-baseline="central" '
                f'fill={quoteattr(color)}>'
                f'{escape(value)}</text>'
            )

        else:
            raise ValueError("UNKNOWN_DRAWING_COMMAND")

    parts.append("</svg>")

    return "\n".join(parts).encode("utf-8")


def render_jpeg(scene):
    # Pillow remains a lazy, JPEG-only dependency.
    from PIL import Image, ImageDraw, ImageFont
    from math import hypot

    image = Image.new(
        "RGB",
        (scene.width, scene.height),
        scene.background,
    )

    draw = ImageDraw.Draw(image)

    fonts = {}

    def font(size, bold):
        key = (size, bold)

        if key not in fonts:
            name = (
                "DejaVuSans-Bold.ttf"
                if bold else "DejaVuSans.ttf"
            )

            try:
                fonts[key] = ImageFont.truetype(
                    name, size,
                )
            except OSError:
                fonts[key] = ImageFont.load_default(
                    size=size,
                )

        return fonts[key]

    try:
        for command in scene.commands:
            kind, *args = command

            if kind == "rect":
                x, y, w, h, fill, stroke = args

                draw.rectangle(
                    (x, y, x + w, y + h),
                    fill=fill,
                    outline=stroke,
                )

            elif kind == "line":
                x1, y1, x2, y2, color, width, dashed = args

                if not dashed:
                    draw.line(
                        (x1, y1, x2, y2),
                        fill=color,
                        width=width,
                    )
                    continue

                length = hypot(x2 - x1, y2 - y1)

                if length == 0:
                    continue

                position = 0.0

                while position < length:
                    a = position / length
                    b = min(
                        position + 9,
                        length,
                    ) / length

                    draw.line(
                        (
                            x1 + (x2 - x1) * a,
                            y1 + (y2 - y1) * a,
                            x1 + (x2 - x1) * b,
                            y1 + (y2 - y1) * b,
                        ),
                        fill=color,
                        width=width,
                    )

                    position += 15

            elif kind == "text":
                x, y, value, size, color, bold, anchor = args

                draw.text(
                    (x, y),
                    value,
                    font=font(size, bold),
                    fill=color,
                    anchor={
                        "start": "lm",
                        "middle": "mm",
                        "end": "rm",
                    }[anchor],
                )

            else:
                raise ValueError(
                    "UNKNOWN_DRAWING_COMMAND"
                )

        buffer = BytesIO()

        image.save(
            buffer,
            format="JPEG",
            quality=92,
            optimize=True,
        )

        return buffer.getvalue()

    finally:
        image.close()


# Shared chart palette.
INK = "#172033"
MUTED = "#64748B"
BORDER = "#CBD5E1"
PANEL = "#F8FAFC"
BUY = "#2563EB"
SELL = "#DC2626"
TP = "#15803D"
VWAP = "#CA8A04"
POC = "#0F766E"
AGGRESSIVE_BUY = "#9333EA"
AGGRESSIVE_SELL = "#C2410C"
VALUE_AREA = "#FCE7F3"


@dataclass(frozen=True)
class PriceMarker:
    label: str
    price: float
    color: str = MUTED
    width: int = 1
    dashed: bool = False
    bold: bool = False


def optional_price(value):
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        return None

    return value if isfinite(value) else None


def required_price(value):
    value = optional_price(value)

    if value is None:
        raise ValueError("INVALID_REQUIRED_PRICE")

    return value


def panel_frame(scene, x, y, w, h, title, subtitle):
    scene.rect(x, y, w, h, PANEL, BORDER)

    scene.text(
        x + 24, y + 30,
        title,
        size=30,
        bold=True,
    )

    scene.text(
        x + 24, y + 64,
        subtitle,
        size=19,
        color=MUTED,
    )


def draw_price_panel(
    scene, x, y, w, h,
    *,
    title,
    subtitle,
    markers,
    value_area=None,
    highlight_range=None,
    label_gap=36,
):
    markers = tuple(markers)

    if not markers:
        raise ValueError("EMPTY_PRICE_PANEL")

    if w < 500 or h < 240:
        raise ValueError("PRICE_PANEL_TOO_SMALL")

    prices = [
        required_price(marker.price)
        for marker in markers
    ]

    top = y + 108
    bottom = y + h - 38

    line_left = x + 24
    line_right = x + int(w * 0.47)
    label_left = line_right + 28

    area = None

    if value_area is not None:
        low = optional_price(value_area[0])
        high = optional_price(value_area[1])

        if (
            low is not None
            and high is not None
            and low <= high
        ):
            area = (low, high)
            prices.extend(area)

    project = price_scale(
        prices,
        top,
        bottom,
    )

    panel_frame(
        scene, x, y, w, h,
        title, subtitle,
    )

    if highlight_range is not None:
        low, high = sorted(
            required_price(v)
            for v in highlight_range
        )

        upper = max(top, project(high))
        lower = min(bottom, project(low))

        if lower > upper:
            scene.rect(
                line_left,
                upper,
                line_right - line_left,
                lower - upper,
                "#DBEAFE",
            )

    if area is not None:
        upper = project(area[1])
        lower = project(area[0])

        scene.rect(
            line_left,
            upper,
            line_right - line_left,
            max(1, lower - upper),
            VALUE_AREA,
        )

    positions = [
        project(marker.price)
        for marker in markers
    ]

    labels = distribute_labels(
        positions,
        top,
        bottom,
        label_gap,
    )

    # Draw all true price levels before label leaders.
    for marker, position in zip(
        markers, positions,
    ):
        scene.line(
            line_left,
            position,
            line_right,
            position,
            marker.color,
            width=marker.width,
            dashed=marker.dashed,
        )

    for marker, position, label_y in zip(
        markers, positions, labels,
    ):
        scene.line(
            line_right,
            position,
            label_left - 8,
            label_y,
            marker.color,
            width=1,
        )

        scene.text(
            label_left,
            label_y,
            (
                marker.label
                + "  "
                + price_text(marker.price)
            ),
            size=22,
            color=marker.color,
            bold=marker.bold,
        )

    return {
        "marker_count": len(markers),
        "price_min": min(prices),
        "price_max": max(prices),
        "positions": tuple(positions),
        "label_positions": tuple(labels),
    }


def ladder_markers(levels, n, side, shared_tp):
    levels = tuple(levels)

    if not levels:
        raise ValueError("EMPTY_LADDER")

    if side not in {"BUY", "SELL"}:
        raise ValueError("INVALID_SIDE")

    if type(n) is not int or not 0 <= n < len(levels):
        raise ValueError("INVALID_ACTIVE_STEP")

    direction_color = BUY if side == "BUY" else SELL

    markers = []

    for i, level in enumerate(levels):
        price = required_price(level["price"])

        if i == n:
            label = f"P{i} [active]"
            color = direction_color
        elif i < n:
            label = f"P{i}"
            color = MUTED
        else:
            label = f"P{i} [next]" if i == n + 1 else f"P{i}"
            color = MUTED

        markers.append(
            PriceMarker(
                label,
                price,
                color,
                width=3 if i == n else 1,
                dashed=i > n,
                bold=i == n,
            )
        )

    markers.append(
        PriceMarker(
            "Shared TP",
            required_price(shared_tp),
            TP,
            width=3,
            dashed=True,
            bold=True,
        )
    )

    return tuple(markers)


def active_zone_markers(
    levels, n, side, shared_tp, current,
    *,
    metrics=None,
):
    full = ladder_markers(
        levels, n, side, shared_tp,
    )

    # The full ladder retains distant projected levels.
    # Magnification focuses on the active level and metrics.
    markers = [full[n]]

    markers.append(
        PriceMarker(
            "Last price",
            required_price(current),
            INK,
            width=3,
            bold=True,
        )
    )

    metrics = metrics or {}

    definitions = (
        ("ladder_vwap", "L-VWAP", VWAP, False),
        ("step_vwap", "S-VWAP", VWAP, True),
        ("ladder_poc", "L-POC", POC, False),
        ("step_poc", "S-POC", POC, True),
        ("ladder_buy_vwap", "L-Buy VWAP", AGGRESSIVE_BUY, False),
        ("ladder_sell_vwap", "L-Sell VWAP", AGGRESSIVE_SELL, False),
        ("step_buy_vwap", "S-Buy VWAP", AGGRESSIVE_BUY, True),
        ("step_sell_vwap", "S-Sell VWAP", AGGRESSIVE_SELL, True),
    )

    for key, label, color, dashed in definitions:
        price = optional_price(metrics.get(key))

        if price is not None:
            markers.append(
                PriceMarker(
                    label,
                    price,
                    color,
                    width=2,
                    dashed=dashed,
                )
            )

    return tuple(markers)


def draw_ladder_panels(
    scene,
    *,
    x,
    y,
    width,
    levels,
    n,
    side,
    shared_tp,
    current,
    metrics=None,
    value_area=None,
):
    levels = tuple(levels)

    full = ladder_markers(
        levels, n, side, shared_tp,
    )

    active = active_zone_markers(
        levels, n, side, shared_tp,
        current,
        metrics=metrics,
    )

    full = full + (
        PriceMarker(
            "Last price",
            required_price(current),
            INK,
            width=3,
            bold=True,
        ),
    )

    gutter = 24
    left_width = (width - gutter) // 2
    right_width = width - gutter - left_width

    # Expand vertically rather than omit deep ladder levels.
    height = max(
        1050,
        146 + (len(full) - 1) * 36 + 72,
        146 + (len(active) - 1) * 36 + 72,
    )

    if (
        x < 0
        or y < 0
        or x + width > scene.width
        or y + height > scene.height
    ):
        raise ValueError("PANELS_EXCEED_CANVAS")

    active_prices = [
        marker.price
        for marker in active
    ]

    if value_area is not None:
        for value in value_area:
            price = optional_price(value)

            if price is not None:
                active_prices.append(price)

    full_info = draw_price_panel(
        scene,
        x, y, left_width, height,
        title="Full ladder",
        subtitle="All levels, shared TP and last price",
        markers=full,
        highlight_range=(
            min(active_prices),
            max(active_prices),
        ),
    )

    active_info = draw_price_panel(
        scene,
        x + left_width + gutter,
        y,
        right_width,
        height,
        title="Active zone",
        subtitle="Active level and metrics - independent scale",
        markers=active,
        value_area=value_area,
    )

    return {
        "height": height,
        "full": full_info,
        "active": active_info,
    }


def ratio_text(value):
    value = optional_price(value)

    if value is None:
        return "N/A"

    return f"{value:+.2%}"


def ratio_color(value):
    value = optional_price(value)

    if value is None or value == 0:
        return MUTED

    return TP if value > 0 else SELL


def flow_source_label(provider, source, status):
    provider = str(provider).lower()
    source = str(source).lower()
    status = str(status).upper()

    if provider == "dukascopy":
        return "Aggressive flow unavailable - Dukascopy"

    if status != "COMPLETE":
        return f"Aggressive flow: {source} / {status}"

    if source == "aggtrade":
        return "Verified trade-level AggTrade data"

    if source == "candle":
        return "Candle-derived OHLCV estimate"

    return "Aggressive-flow source unspecified"


def draw_chart_header(
    scene,
    *,
    x,
    y,
    width,
    symbol,
    market,
    side,
    percentage,
    period,
    source_label,
    active_step,
):
    from decimal import Decimal

    fraction = Decimal(str(percentage))

    if not fraction.is_finite() or fraction <= 0:
        raise ValueError("INVALID_CHART_PERCENTAGE")

    if side not in {"BUY", "SELL"}:
        raise ValueError("INVALID_CHART_SIDE")

    direction_color = BUY if side == "BUY" else SELL

    scene.rect(
        x, y, width, 166,
        PANEL, BORDER,
    )

    scene.text(
        x + 24, y + 32,
        f"{symbol} | {market} | {side}",
        size=38,
        bold=True,
        color=direction_color,
    )

    scene.text(
        x + 24, y + 76,
        f"GoldenFib Backtest | Active step P{active_step}",
        size=26,
        bold=True,
    )

    scene.text(
        x + 24, y + 112,
        (
            f"Percentage: {fraction} "
            f"({fraction * 100:g}%)"
            f" | {period}"
        ),
        size=22,
        color=MUTED,
    )

    scene.text(
        x + 24, y + 144,
        source_label,
        size=22,
        color=INK,
        bold=True,
    )

    return 166


def draw_metrics_table(
    scene,
    *,
    x,
    y,
    width,
    metrics,
    ladder_flow=None,
    step_flow=None,
    value_area=None,
    current=None,
    shared_tp=None,
):
    metrics = metrics or {}
    ladder_flow = ladder_flow or {}
    step_flow = step_flow or {}

    height = 432

    if (
        x < 0
        or y < 0
        or width < 1000
        or x + width > scene.width
        or y + height > scene.height
    ):
        raise ValueError("METRICS_EXCEED_CANVAS")

    scene.rect(
        x, y, width, height,
        PANEL, BORDER,
    )

    scene.text(
        x + 24, y + 30,
        "Current ladder and step metrics",
        size=30,
        bold=True,
    )

    metric_x = x + 30
    ladder_x = x + int(width * 0.53)
    step_x = x + width - 32

    for px, label, anchor in (
        (metric_x, "Metric", "start"),
        (ladder_x, "Whole ladder", "end"),
        (step_x, "Active step", "end"),
    ):
        scene.text(
            px, y + 78,
            label,
            size=23,
            color=MUTED,
            bold=True,
            anchor=anchor,
        )

    rows = (
        (
            "VWAP",
            metrics.get("ladder_vwap"),
            metrics.get("step_vwap"),
            VWAP,
            False,
        ),
        (
            "POC",
            metrics.get("ladder_poc"),
            metrics.get("step_poc"),
            POC,
            False,
        ),
        (
            "Aggressive buy VWAP",
            ladder_flow.get("buy_vwap"),
            step_flow.get("buy_vwap"),
            AGGRESSIVE_BUY,
            False,
        ),
        (
            "Aggressive sell VWAP",
            ladder_flow.get("sell_vwap"),
            step_flow.get("sell_vwap"),
            AGGRESSIVE_SELL,
            False,
        ),
        (
            "Delta ratio",
            ladder_flow.get("delta_ratio"),
            step_flow.get("delta_ratio"),
            INK,
            True,
        ),
    )

    for i, (
        label, ladder, step, color, ratio,
    ) in enumerate(rows):

        row_y = y + 120 + i * 44

        if i % 2 == 0:
            scene.rect(
                x + 16,
                row_y - 20,
                width - 32,
                40,
                "#FFFFFF",
            )

        scene.text(
            metric_x,
            row_y,
            label,
            size=24,
            color=color,
        )

        formatter = ratio_text if ratio else price_text

        for px, value in (
            (ladder_x, ladder),
            (step_x, step),
        ):
            scene.text(
                px,
                row_y,
                formatter(value),
                size=24,
                color=(
                    ratio_color(value)
                    if ratio else color
                ),
                bold=True,
                anchor="end",
            )

    low, high = value_area or (None, None)

    scene.line(
        x + 24, y + 324,
        x + width - 24, y + 324,
        BORDER,
    )

    scene.text(
        metric_x, y + 354,
        f"70% value area: {price_text(low)} - {price_text(high)}",
        size=24,
        color=POC,
    )

    scene.text(
        metric_x, y + 398,
        f"Last price: {price_text(current)}",
        size=24,
        bold=True,
    )

    scene.text(
        step_x, y + 398,
        f"Shared TP: {price_text(shared_tp)}",
        size=24,
        color=TP,
        bold=True,
        anchor="end",
    )

    return height


def normalize_history(history):
    if history is None:
        return ()

    if not isinstance(history, dict):
        raise ValueError("INVALID_HISTORY")

    rows = {}

    for key, row in history.items():
        if type(key) is int:
            step = key
        elif (
            isinstance(key, str)
            and key.isascii()
            and key.isdigit()
            and len(key) <= 3
        ):
            step = int(key)
        else:
            raise ValueError("INVALID_HISTORY_STEP")

        if not 0 <= step <= 40:
            raise ValueError("HISTORY_STEP_OUT_OF_RANGE")

        if step in rows:
            raise ValueError("DUPLICATE_HISTORY_STEP")

        if not isinstance(row, dict):
            raise ValueError("INVALID_HISTORY_ROW")

        rows[step] = row

    return tuple(sorted(rows.items()))


def history_table_height(history):
    rows = normalize_history(history)

    if not rows:
        return 132

    return 150 + len(rows) * 40


def draw_history_table(
    scene,
    *,
    x,
    y,
    width,
    history,
    active_step,
    unavailable_reason=None,
):
    rows = normalize_history(history)

    height = history_table_height(history)

    if (
        x < 0
        or y < 0
        or width < 1500
        or x + width > scene.width
        or y + height > scene.height
    ):
        raise ValueError("HISTORY_EXCEEDS_CANVAS")

    scene.rect(
        x, y, width, height,
        PANEL, BORDER,
    )

    scene.text(
        x + 24, y + 30,
        "Per-step aggressive-flow history",
        size=30,
        bold=True,
    )

    if not rows:
        scene.text(
            x + 24, y + 88,
            unavailable_reason
            or "No aggressive-flow history available",
            size=23,
            color=MUTED,
        )

        return height

    scene.text(
        x + 24, y + 65,
        (
            f"{len(rows)} recorded steps | "
            "L = ladder cumulative | S = step window"
        ),
        size=21,
        color=MUTED,
    )

    columns = (
        (0.025, "Step", None),
        (0.205, "L-Buy VWAP", "ladder_buy_vwap"),
        (0.365, "L-Sell VWAP", "ladder_sell_vwap"),
        (0.485, "L-Delta", "ladder_delta_ratio"),
        (0.655, "S-Buy VWAP", "buy_vwap"),
        (0.815, "S-Sell VWAP", "sell_vwap"),
        (0.975, "S-Delta", "delta_ratio"),
    )

    for fraction, label, key in columns:
        scene.text(
            x + int(width * fraction),
            y + 108,
            label,
            size=20,
            color=MUTED,
            bold=True,
            anchor="start" if key is None else "end",
        )

    for index, (step, row) in enumerate(rows):
        row_y = y + 146 + index * 40

        is_active = step == active_step

        fill = (
            "#DBEAFE"
            if is_active
            else "#FFFFFF"
            if index % 2 == 0
            else PANEL
        )

        scene.rect(
            x + 12,
            row_y - 18,
            width - 24,
            36,
            fill,
        )

        for fraction, label, key in columns:
            px = x + int(width * fraction)

            if key is None:
                text = (
                    f"P{step} *"
                    if is_active else f"P{step}"
                )

                color = BUY if is_active else INK
                anchor = "start"

            elif key.endswith("delta_ratio"):
                value = row.get(key)

                text = ratio_text(value)
                color = ratio_color(value)
                anchor = "end"

            else:
                text = price_text(row.get(key))
                color = INK
                anchor = "end"

            scene.text(
                px,
                row_y,
                text,
                size=22,
                color=color,
                bold=is_active,
                anchor=anchor,
            )

    return height


def draw_chart_notes(
    scene,
    *,
    x,
    y,
    width,
    levels,
    shared_tp,
):
    nonpositive = any(
        required_price(level["price"]) <= 0
        for level in levels
    ) or required_price(shared_tp) <= 0

    scene.text(
        x + 12, y + 22,
        "Historical simulation only. Not a live order or executable quote.",
        size=21,
        color=MUTED,
    )

    if nonpositive:
        scene.text(
            x + 12, y + 54,
            "Non-positive prices are mathematical projections, not executable prices.",
            size=21,
            color=SELL,
            bold=True,
        )

    return 80


def build_chart_scene(
    *,
    symbol,
    market,
    side,
    percentage,
    period,
    source_label,
    levels,
    n,
    shared_tp,
    current,
    metrics,
    ladder_flow=None,
    step_flow=None,
    history=None,
    value_area=None,
    unavailable_reason=None,
):
    """Build one scene for both JPEG and SVG rendering."""

    levels = tuple(levels)
    history = history or {}
    metrics = dict(metrics or {})
    ladder_flow = ladder_flow or {}
    step_flow = step_flow or {}

    if not 1 <= len(levels) <= 43:
        raise ValueError("INVALID_CHART_LEVEL_COUNT")

    metrics.update({
        "ladder_buy_vwap": ladder_flow.get("buy_vwap"),
        "ladder_sell_vwap": ladder_flow.get("sell_vwap"),
        "step_buy_vwap": step_flow.get("buy_vwap"),
        "step_sell_vwap": step_flow.get("sell_vwap"),
    })

    full_count = len(levels) + 2

    panel_height = max(
        1050,
        146 + (full_count - 1) * 36 + 72,
    )

    history_height = history_table_height(history)

    width = 2000
    margin = 30
    gap = 20

    height = (
        margin * 2
        + 166
        + panel_height
        + 432
        + history_height
        + 80
        + gap * 4
    )

    if height > 4600:
        raise ValueError("CHART_CANVAS_TOO_LARGE")

    scene = Scene(width, height)

    content_width = width - margin * 2

    y = margin

    y += draw_chart_header(
        scene,
        x=margin,
        y=y,
        width=content_width,
        symbol=symbol,
        market=market,
        side=side,
        percentage=percentage,
        period=period,
        source_label=source_label,
        active_step=n,
    ) + gap

    panel_info = draw_ladder_panels(
        scene,
        x=margin,
        y=y,
        width=content_width,
        levels=levels,
        n=n,
        side=side,
        shared_tp=shared_tp,
        current=current,
        metrics=metrics,
        value_area=value_area,
    )

    if panel_info["height"] != panel_height:
        raise RuntimeError("CHART_PANEL_HEIGHT_MISMATCH")

    y += panel_height + gap

    y += draw_metrics_table(
        scene,
        x=margin,
        y=y,
        width=content_width,
        metrics=metrics,
        ladder_flow=ladder_flow,
        step_flow=step_flow,
        value_area=value_area,
        current=current,
        shared_tp=shared_tp,
    ) + gap

    y += draw_history_table(
        scene,
        x=margin,
        y=y,
        width=content_width,
        history=history,
        active_step=n,
        unavailable_reason=unavailable_reason,
    ) + gap

    y += draw_chart_notes(
        scene,
        x=margin,
        y=y,
        width=content_width,
        levels=levels,
        shared_tp=shared_tp,
    )

    if y + margin != height:
        raise RuntimeError("CHART_HEIGHT_MISMATCH")

    return scene
