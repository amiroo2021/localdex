from decimal import Decimal
from types import SimpleNamespace

import pytest

from plugins.backtest.replay_display import replay_display
from plugins.backtest.telegram_delivery import (
    progress_text,
    progress_keyboard,
)
from plugins.backtest.web_results import progress_content


def snapshot(phase="candles", status="RUNNING", **fields):
    progress = {
        "phase": phase,
        "side": "BUY",
        "done": 6500,
        "total": 10000,
        "rate": 1250.0,
        "eta_seconds": 2.8,
        **fields,
    }

    return SimpleNamespace(
        stage="replay",
        status=status,
        progress=progress,
        elapsed_seconds=53,
        job_id="a" * 32,
    )


def request():
    return SimpleNamespace(
        provider="binance",
        market="futures",
        symbol="SOLUSDT",
        side="BUY",
        percentage=Decimal("0.1"),
    )


@pytest.mark.parametrize(
    "phase,unit",
    [("candles", "Candles"), ("events", "Events")],
)
def test_both_frontends(phase, unit):
    snap = snapshot(phase)

    telegram = progress_text(request(), snap)
    web = progress_content(snap, "test-csrf")

    for output in (telegram, web):
        assert "65.0%" in output
        assert f"{unit}: 6,500 / 10,000" in output
        assert "1,250" in output
        assert "Stage ETA: 2s" in output
        assert "Elapsed: 53s" in output

    assert "█" in telegram
    assert "<progress" in web
    assert progress_keyboard(snap) is not None
    assert "Cancel backtest" in web


def test_metrics_has_no_fake_percentage():
    snap = snapshot("metrics")

    for output in (
        progress_text(request(), snap),
        progress_content(snap, "test-csrf"),
    ):
        assert "Calculating replay metrics" in output
        assert "65.0%" not in output
        assert "Stage ETA" not in output


@pytest.mark.parametrize(
    "status",
    ["CANCELLING", "CANCELLED", "FAILED", "COMPLETE"],
)
def test_terminal_and_cancelling_status(status):
    snap = snapshot(status=status)

    assert replay_display(snap) is None
    assert progress_keyboard(snap) is None

    assert "65.0%" not in progress_text(request(), snap)
    assert "<progress" not in progress_content(
        snap, "test-csrf"
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"total": 0},
        {"done": -1},
        {"done": 10001},
        {"done": "6500"},
    ],
)
def test_invalid_counters(fields):
    _, pct, lines = replay_display(snapshot(**fields))

    assert pct is None
    assert lines == []


def test_zero_progress():
    _, pct, lines = replay_display(
        snapshot(done=0, rate=0, eta_seconds=None)
    )

    assert pct == 0
    assert lines == ["Candles: 0 / 10,000"]
