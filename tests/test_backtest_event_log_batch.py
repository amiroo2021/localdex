from decimal import Decimal

import pytest

from plugins.backtest.GoldenFib.goldenfibo.engine.config import (
    EngineConfig, Side, OhlcResolveMode,
)
from plugins.backtest.GoldenFib.goldenfibo.engine.engine import (
    GoldenFiboEngine,
)
from plugins.backtest.GoldenFib.goldenfibo.feeders.historical_ohlc import (
    collect_ohlc_events,
)
from plugins.backtest.GoldenFib.goldenfibo.session.event_log import (
    EventLog,
)
from plugins.backtest.GoldenFib.goldenfibo.session.runner import (
    run_ohlc_on_engine,
)


@pytest.mark.parametrize("side", [Side.BUY, Side.SELL])
@pytest.mark.parametrize("mode", list(OhlcResolveMode))
@pytest.mark.parametrize("capacity", [1, 10, 100, 200000])
def test_batch_retention_matches_original(side, mode, capacity):
    rows = [
        [
            1735689600000 + i * 60000,
            "100", "102", "98", "100",
            "100", 0, "10000",
        ]
        for i in range(300)
    ]

    cfg = EngineConfig(
        side=side,
        percentage=Decimal("0.001"),
        symbol="SOLUSDT",
    )

    original = GoldenFiboEngine(cfg)
    expected_log = EventLog(max_keep=capacity)
    expected_domain = []

    events = collect_ohlc_events(
        rows, cfg, mode=mode
    )

    for event in events:
        result = original.on_event(event)
        expected_domain.extend(result.events)
        expected_log.extend(result.events)

    candidate = GoldenFiboEngine(cfg)
    actual_log = EventLog(max_keep=capacity)

    result = run_ohlc_on_engine(
        candidate,
        rows,
        mode=mode,
        event_log=actual_log,
    )

    assert candidate.state == original.state
    assert result.events == events
    assert result.domain == expected_domain
    assert actual_log.events == expected_log.events
    assert actual_log.summary_counts() == (
        expected_log.summary_counts()
    )
    assert result.bars_processed == len(rows)
