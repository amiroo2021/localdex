"""Backtest / historical replay runner (OHLC → MarketEvents → one GoldenFiboEngine)."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
import time
from typing import Callable, List, Optional, Sequence

from ..engine.config import EngineConfig, OhlcResolveMode, Side
from ..engine.engine import EngineResult, GoldenFiboEngine
from ..engine.events import DomainEvent, MarketEvent
from ..feeders.historical_ohlc import HistoricalOhlcFeeder, apply_ohlc_to_engine, collect_ohlc_events, count_ambiguous
from ..marketdata.timeframes import interval_ms, require_aligned, validate_interval
from .event_log import EventLog

ProgressCb = Callable[[dict], None]


@dataclass
class HistRunResult:
    engine: GoldenFiboEngine
    events: List[MarketEvent]
    domain: List[DomainEvent]
    klines: List[list]
    ambiguity_count: int
    bars_processed: int
    start_ms: int
    end_ms: int
    event_log: EventLog = field(default_factory=EventLog)


def run_ohlc_on_engine(
    engine: GoldenFiboEngine,
    candles: Sequence[Sequence],
    *,
    mode: OhlcResolveMode = OhlcResolveMode.LEGACY,
    event_log: Optional[EventLog] = None,
    progress_every: int = 0,
    on_progress: Optional[ProgressCb] = None,
    max_events: int | None = None,
    replay_progress: Optional[ProgressCb] = None,
    check_cancel: Optional[Callable[[], None]] = None,
) -> HistRunResult:
    """Apply OHLC-derived MarketEvents to an existing engine (no new engine object)."""
    cfg = engine.config
    def checkpoint():
        if check_cancel is not None:
            check_cancel()

    def report(phase, done, total, started):
        checkpoint()
        if replay_progress is not None:
            elapsed = max(time.monotonic() - started, 0.000001)
            rate = done / elapsed
            replay_progress({
                "phase": phase,
                "done": done,
                "total": total,
                "pct": 100.0 * done / max(1, total),
                "rate": rate,
                "eta_seconds": (
                    (total - done) / rate if rate else None
                ),
                "phase_elapsed": elapsed,
            })
        checkpoint()

    checkpoint()

    if replay_progress is None and check_cancel is None:
        events = collect_ohlc_events(
            candles, cfg, mode=mode, max_events=max_events
        )
    else:
        feeder = HistoricalOhlcFeeder(candles, cfg, mode=mode)
        shadow = GoldenFiboEngine(cfg)
        events = []
        started = time.monotonic()
        last_report = started
        candle_total = len(candles)

        report("candles", 0, candle_total, started)

        for index, candle in enumerate(feeder.candles, 1):
            checkpoint()

            for event in feeder._events_for_candle(candle, shadow):
                events.append(event)
                if max_events is not None and len(events) > max_events:
                    raise RuntimeError(
                        f"historical replay exceeded max_events={max_events}"
                    )

            if index % 256 == 0 or index == candle_total:
                now = time.monotonic()
                if now - last_report >= 0.5 or index == candle_total:
                    report("candles", index, candle_total, started)
                    last_report = now

        del shadow, feeder

    domain: List[DomainEvent] = []
    total = len(events)
    started = time.monotonic()
    last_report = started
    report("events", 0, total, started)

    for i, ev in enumerate(events):
        checkpoint()
        result: EngineResult = engine.on_event(ev)
        domain.extend(result.events)

        # Preserve incremental visibility for legacy callbacks.
        if event_log is not None and on_progress is not None:
            event_log.extend(result.events)

        if replay_progress is not None:
            if (i + 1) % 256 == 0 or i + 1 == total:
                now = time.monotonic()
                if now - last_report >= 0.5 or i + 1 == total:
                    report("events", i + 1, total, started)
                    last_report = now

        if on_progress and progress_every and (i + 1) % progress_every == 0:
            on_progress(
                {
                    "bars_hint": i + 1,
                    "events_done": i + 1,
                    "events_total": total,
                    "pct": 100.0 * (i + 1) / max(1, total),
                }
            )
    # The complete domain history is already retained above.
    # Batch retention avoids repeatedly copying a full event log.
    checkpoint()
    if event_log is not None and on_progress is None:
        event_log.extend(domain)
    if on_progress and total:
        on_progress(
            {
                "events_done": total,
                "events_total": total,
                "pct": 100.0,
            }
        )
    return HistRunResult(
        engine=engine,
        events=events,
        domain=domain,
        klines=list(candles),
        ambiguity_count=count_ambiguous(events),
        bars_processed=len(candles),
        start_ms=int(candles[0][0]) if candles else 0,
        end_ms=int(candles[-1][0]) + 1 if candles else 0,
        event_log=event_log or EventLog(),
    )


def new_engine_for_run(
    *,
    side: Side,
    percentage: Decimal,
    symbol: str,
    timeframe: str,
) -> GoldenFiboEngine:
    validate_interval(timeframe)
    return GoldenFiboEngine(
        EngineConfig(side=side, percentage=percentage, symbol=symbol.upper())
    )



def apply_ohlc_page(
    engine: GoldenFiboEngine,
    candles: Sequence[Sequence],
    *,
    mode: OhlcResolveMode = OhlcResolveMode.LEGACY,
    event_log: Optional[EventLog] = None,
) -> HistRunResult:
    """Stream one OHLC page into an existing engine (no shadow re-seed)."""
    market, domain, amb = apply_ohlc_to_engine(engine, candles, mode=mode)
    if event_log is not None:
        event_log.extend(domain)
    return HistRunResult(
        engine=engine,
        events=market,
        domain=domain,
        klines=list(candles),
        ambiguity_count=amb,
        bars_processed=len(candles),
        start_ms=int(candles[0][0]) if candles else 0,
        end_ms=int(candles[-1][0]) + 1 if candles else 0,
        event_log=event_log or EventLog(),
    )
