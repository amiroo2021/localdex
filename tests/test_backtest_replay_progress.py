import pytest

from plugins.backtest.service import run_backtest
from plugins.backtest.acquisition.archive import AcquisitionCancelled


def rows():
    return [
        [
            1735689600000 + i * 60000,
            "100", "102", "98", "100",
            "100", 1735689659999 + i * 60000,
            "10000", 100, "50", "5000", "0",
        ]
        for i in range(600)
    ]


def replay(**kwargs):
    return run_backtest(
        rows(),
        side="BUY",
        percentage="0.001",
        symbol="SOLUSDT",
        **kwargs,
    )


def test_progress_preserves_results():
    baseline = replay()
    updates = []

    result = replay(replay_progress=updates.append)

    assert result.engine.state == baseline.engine.state
    assert result.state_payload == baseline.state_payload
    assert result.event_log.events == baseline.event_log.events
    assert result.recent_domain == baseline.recent_domain
    assert result.ambiguity_count == baseline.ambiguity_count
    assert result.bars_processed == 600

    for phase in ("candles", "events"):
        values = [
            x for x in updates if x["phase"] == phase
        ]

        assert values
        assert values[0]["done"] == 0
        assert values[-1]["pct"] == 100.0
        assert values[-1]["done"] == values[-1]["total"]
        assert values[-1]["eta_seconds"] == 0

        counts = [x["done"] for x in values]
        assert counts == sorted(counts)

    assert updates[-1]["phase"] == "metrics"


@pytest.mark.parametrize("phase", ["candles", "events", "metrics"])
def test_cancellation_releases_engine_slot(phase):
    cancelled = False

    def progress(payload):
        nonlocal cancelled
        if payload["phase"] == phase:
            cancelled = True

    def checkpoint():
        if cancelled:
            raise AcquisitionCancelled("BACKTEST_CANCELLED")

    with pytest.raises(AcquisitionCancelled):
        replay(
            replay_progress=progress,
            check_cancel=checkpoint,
        )

    # A cancelled run must not prevent another backtest.
    assert replay().bars_processed == 600


def test_cancellation_inside_candle_processing():
    checks = 0

    def checkpoint():
        nonlocal checks
        checks += 1
        if checks >= 100:
            raise AcquisitionCancelled("BACKTEST_CANCELLED")

    with pytest.raises(AcquisitionCancelled):
        replay(check_cancel=checkpoint)

    assert checks == 100


def test_event_budget_preserved():
    with pytest.raises(RuntimeError, match="max_events"):
        replay(
            max_events=1,
            replay_progress=lambda payload: None,
        )
