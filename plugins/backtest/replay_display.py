"""Shared historical replay progress presentation."""

import math


def duration_text(seconds):
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    if hours:
        return f"{hours}h {minutes:02d}m {seconds:02d}s"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def valid_number(value):
    return (
        type(value) in (int, float)
        and math.isfinite(value)
        and value >= 0
    )


def replay_display(snapshot):
    """Return stage label, percentage and detail lines."""

    if snapshot.status != "RUNNING":
        return None

    if snapshot.stage == "historical":
        return historical_display(snapshot)

    if snapshot.stage != "replay":
        return None

    progress = getattr(snapshot, "progress", {}) or {}
    phase = progress.get("phase")
    side = progress.get("side")

    labels = {
        "candles": "Processing historical candles",
        "events": "Applying historical events",
        "metrics": "Calculating replay metrics",
    }

    if phase not in labels:
        return None

    label = labels[phase]

    if side in ("BUY", "SELL"):
        label += f" ({side})"

    if phase == "metrics":
        return label, None, []

    done = progress.get("done")
    total = progress.get("total")

    if (
        type(done) is not int
        or type(total) is not int
        or not 0 <= done <= total
        or total == 0
    ):
        return label, None, []

    pct = 100.0 * done / total

    unit = "candles" if phase == "candles" else "events"

    lines = [
        f"{unit.capitalize()}: {done:,} / {total:,}"
    ]

    rate = progress.get("rate")

    if valid_number(rate) and rate > 0:
        lines.append(f"Speed: {rate:,.0f} {unit}/s")

    eta = progress.get("eta_seconds")

    if valid_number(eta):
        lines.append(f"Stage ETA: {duration_text(eta)}")

    return label, pct, lines


def telegram_bar(pct):
    filled = min(20, max(0, int(pct / 5)))

    return (
        "[" + "█" * filled
        + "░" * (20 - filled)
        + f"] {pct:.1f}%"
    )


def historical_display(snapshot):
    progress = getattr(snapshot, "progress", {}) or {}
    phase = progress.get("phase")

    labels = {
        "download": "Downloading historical data",
        "loading": "Loading historical data",
        "validating": "Validating historical data",
        "ready": "Historical data ready",
    }

    label = labels.get(phase, "Loading historical data")
    done = progress.get("done")
    total = progress.get("total")

    if (
        type(done) is not int
        or type(total) is not int
        or not 0 <= done <= total
        or total == 0
    ):
        return label, None, []

    unit = (
        "days" if progress.get("unit") == "days"
        else "candles"
    )

    pct = 100.0 * done / total
    lines = [f"{unit.capitalize()}: {done:,} / {total:,}"]

    rate = progress.get("rate")
    if valid_number(rate) and rate > 0:
        lines.append(f"Speed: {rate:,.1f} {unit}/s")

    eta = progress.get("eta_seconds")
    if valid_number(eta):
        lines.append(f"Stage ETA: {duration_text(eta)}")

    return label, pct, lines
