"""Shared historical execution for Telegram and WebTrade.

No live trading, exchange credentials, Telegram transport,
or web server dependencies.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from threading import Lock
from typing import Any, Callable

from . import historical, service, aggressive_flow
from .acquisition.archive import AcquisitionCancelled
from .limits import (
    validate_duration,
    candle_budget,
    event_budget,
)


_MINUTE_MS = 60_000
_EXECUTION_LOCK = Lock()


class BacktestExecutionError(RuntimeError):
    """Historical execution could not be completed."""


class BacktestBusy(BacktestExecutionError):
    """Another local backtest is already running."""


@dataclass(frozen=True)
class BacktestRequest:
    provider: str
    symbol: str
    side: str
    percentage: Decimal
    start_ms: int
    end_ms: int
    market: str = "spot"
    price_side: str = "bid"
    aggressor_source: str = "candle"


@dataclass(frozen=True)
class SideResult:
    side: str
    replay: Any
    aggressive_flow: dict


@dataclass(frozen=True)
class BacktestResult:
    request: BacktestRequest
    candle_count: int
    sides: tuple[SideResult, ...]
    historical_metadata: Any = None


def _check_cancel(cancelled):
    if cancelled is not None and cancelled():
        raise AcquisitionCancelled(
            "BACKTEST_CANCELLED"
        )


def validate_request(
    request: BacktestRequest,
    *,
    now_ms: int | None = None,
) -> BacktestRequest:
    """Validate before opening caches or making HTTP requests."""

    if not isinstance(request, BacktestRequest):
        raise ValueError("INVALID_BACKTEST_REQUEST")

    if request.provider not in {"binance", "dukascopy"}:
        raise ValueError("INVALID_HISTORICAL_PROVIDER")

    if request.market not in {"spot", "futures"}:
        raise ValueError("INVALID_BINANCE_MARKET")

    if request.price_side not in {"bid", "ask"}:
        raise ValueError("INVALID_PRICE_SIDE")

    if request.aggressor_source not in {
        "candle", "aggtrade"
    }:
        raise ValueError("INVALID_AGGRESSOR_SOURCE")

    if (
        request.provider == "dukascopy"
        and request.aggressor_source == "aggtrade"
    ):
        raise ValueError(
            "DUKASCOPY_AGGTRADE_UNAVAILABLE"
        )

    if not isinstance(request.symbol, str):
        raise ValueError("INVALID_SYMBOL")

    symbol = request.symbol.strip().upper()

    if not re.fullmatch(r"[A-Z0-9]{1,40}", symbol):
        raise ValueError("INVALID_SYMBOL")

    if not isinstance(request.side, str):
        raise ValueError("INVALID_BACKTEST_SIDE")

    side = request.side.upper()

    if side not in {"BUY", "SELL", "BOTH"}:
        raise ValueError("INVALID_BACKTEST_SIDE")

    try:
        percentage = Decimal(str(request.percentage))
    except (InvalidOperation, ValueError):
        raise ValueError(
            "INVALID_BACKTEST_PERCENTAGE"
        ) from None

    if (
        not percentage.is_finite()
        or percentage <= 0
        or percentage >= 100
    ):
        raise ValueError(
            "INVALID_BACKTEST_PERCENTAGE"
        )

    start = request.start_ms
    end = request.end_ms

    if type(start) is not int or type(end) is not int:
        raise ValueError("INVALID_HISTORICAL_INTERVAL")

    if start < 0 or end <= start:
        raise ValueError("INVALID_HISTORICAL_INTERVAL")

    if start % _MINUTE_MS or end % _MINUTE_MS:
        raise ValueError(
            "INTERVAL_MUST_ALIGN_TO_MINUTES"
        )

    if now_ms is None:
        now_ms = int(
            datetime.now(timezone.utc).timestamp()
            * 1000
        )

    closed_before = (
        now_ms // _MINUTE_MS
    ) * _MINUTE_MS

    if end > closed_before:
        raise ValueError(
            "HISTORICAL_INTERVAL_NOT_CLOSED"
        )

    if request.provider == "dukascopy":
        day_ms = 86_400_000

        if start % day_ms or end % day_ms:
            raise ValueError(
                "DUKASCOPY_REQUIRES_UTC_DAY_INTERVAL"
            )

        if end > (now_ms // day_ms) * day_ms:
            raise ValueError(
                "DUKASCOPY_DAY_NOT_CLOSED"
            )

    validate_duration(start, end)

    return BacktestRequest(
        provider=request.provider,
        symbol=symbol,
        side=side,
        percentage=percentage,
        start_ms=start,
        end_ms=end,
        market=request.market,
        price_side=request.price_side,
        aggressor_source=request.aggressor_source,
    )


def _validate_candles(rows, request):
    if not rows:
        raise BacktestExecutionError(
            "NO_HISTORICAL_CANDLES"
        )

    if len(rows) > candle_budget(request):
        raise BacktestExecutionError(
            "BACKTEST_CANDLE_LIMIT"
        )

    previous = None

    for row in rows:
        if len(row) < 6:
            raise BacktestExecutionError(
                "INVALID_HISTORICAL_CANDLE"
            )

        timestamp = int(row[0])

        if (
            timestamp < request.start_ms
            or timestamp >= request.end_ms
            or timestamp % _MINUTE_MS
        ):
            raise BacktestExecutionError(
                "CANDLE_OUTSIDE_REQUESTED_INTERVAL"
            )

        if previous is not None:
            if timestamp <= previous:
                raise BacktestExecutionError(
                    "UNORDERED_HISTORICAL_CANDLES"
                )

            if (
                request.provider == "binance"
                and timestamp != previous + _MINUTE_MS
            ):
                raise BacktestExecutionError(
                    "INCOMPLETE_BINANCE_CANDLE_COVERAGE"
                )

        previous = timestamp

    if request.provider == "binance":
        expected = (
            request.end_ms - request.start_ms
        ) // _MINUTE_MS

        if (
            len(rows) != expected
            or int(rows[0][0]) != request.start_ms
            or int(rows[-1][0])
            != request.end_ms - _MINUTE_MS
        ):
            raise BacktestExecutionError(
                "INCOMPLETE_BINANCE_CANDLE_COVERAGE"
            )


def execute_backtest(
    request: BacktestRequest,
    *,
    cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[dict], None] | None = None,
    acquisition_limits=None,
) -> BacktestResult:
    """Execute a validated historical backtest synchronously.

    Frontends must call this outside their event loop.

    Cancellation is cooperative. An in-progress engine
    call or blocking HTTP operation may need to return
    before cancellation can be observed.
    """

    request = validate_request(request)

    _check_cancel(cancelled)

    if not _EXECUTION_LOCK.acquire(blocking=False):
        raise BacktestBusy("BACKTEST_BUSY")

    try:
        return _execute(
            request,
            cancelled=cancelled,
            on_progress=on_progress,
            acquisition_limits=acquisition_limits,
        )
    finally:
        _EXECUTION_LOCK.release()


def _execute(
    request,
    *,
    cancelled,
    on_progress,
    acquisition_limits,
):
    def emit(stage, **fields):
        _check_cancel(cancelled)

        if on_progress is not None:
            on_progress({
                "stage": stage,
                **fields,
            })

        _check_cancel(cancelled)

    historical_phase = None
    historical_started = time.monotonic()

    def historical_progress(payload):
        nonlocal historical_phase, historical_started

        stage = payload.get("stage")
        phase = payload.get("phase")
        done = total = None
        unit = "candles"

        if phase == "loading":
            done = payload.get("done")
            total = payload.get("total")

        elif stage == "downloading_gaps":
            phase = "download"

            if "artifact_total" in payload:
                done = payload.get("artifact_done")
                total = payload.get("artifact_total")
                unit = "days"
            else:
                done = payload.get("download_done")
                total = payload.get("download_total")

        elif stage == "validating":
            phase = "validating"

        elif stage == "cache_ready":
            phase = "ready"

        else:
            phase = "loading"

        if phase != historical_phase:
            historical_phase = phase
            historical_started = time.monotonic()

        rate = eta = None

        if (
            type(done) is int
            and type(total) is int
            and 0 <= done <= total
            and total > 0
        ):
            elapsed = time.monotonic() - historical_started
            rate = payload.get("rate")

            if rate is None and elapsed > 0:
                rate = done / elapsed

            if rate and rate > 0:
                eta = (total - done) / rate

        emit(
            "historical",
            phase=phase,
            done=done,
            total=total,
            unit=unit,
            rate=rate,
            eta_seconds=eta,
        )

    def acquisition_progress(payload):
        emit(
            "aggregate_acquisition",
            detail=dict(payload),
        )

    emit("starting")

    historical_metadata = None

    if request.provider == "binance":
        rows = historical.fetch_binance(
            request.symbol,
            request.market,
            request.start_ms,
            request.end_ms,
            on_progress=historical_progress,
        )
    else:
        rows = historical.fetch_dukascopy(
            request.symbol,
            request.price_side,
            request.start_ms,
            request.end_ms,
            on_progress=historical_progress,
        )


    _check_cancel(cancelled)

    _validate_candles(rows, request)

    emit(
        "historical_ready",
        candle_count=len(rows),
    )

    sides = (
        ("BUY", "SELL")
        if request.side == "BOTH"
        else (request.side,)
    )

    results = []

    for side in sides:
        emit("replay", side=side)

        def replay_progress(payload):
            emit("replay", side=side, **payload)

        replay = service.run_backtest(
            rows,
            side=side,
            percentage=request.percentage,
            symbol=request.symbol,
            timeframe="1m",
            max_candles=candle_budget(request),
            max_events=event_budget(request),
            replay_progress=replay_progress,
            check_cancel=lambda: _check_cancel(cancelled),
        )

        _check_cancel(cancelled)

        if replay.bars_processed != len(rows):
            raise BacktestExecutionError(
                "INCOMPLETE_ENGINE_REPLAY"
            )

        results.append((side, replay))

    cache = None

    if (
        request.provider == "binance"
        and request.aggressor_source == "aggtrade"
    ):
        from .acquisition.orchestrator import (
            ensure_verified_coverage,
        )

        from .aggressive_flow import (
            _active_ladder_start_ts,
            _active_step_start_ts,
        )

        starts = []

        for _, replay in results:
            state = replay.engine.state

            if not state.legs:
                continue

            ladder_start = _active_ladder_start_ts(state)
            step_start = _active_step_start_ts(state)

            for start in (ladder_start, step_start):
                if start is not None:
                    starts.append(int(start))

        if starts:
            required_start = min(starts)
            required_end = (
                int(rows[-1][0]) + _MINUTE_MS - 1
            )

            if (
                required_start < request.start_ms
                or required_start > required_end
            ):
                raise BacktestExecutionError(
                    "INVALID_AGGREGATE_INTERVAL"
                )

            emit(
                "aggregate_acquisition",
                start_ms=required_start,
                end_ms=required_end,
            )

            cache = service.open_aggtrade_cache()

            ensure_verified_coverage(
                cache,
                request.market,
                request.symbol,
                required_start,
                required_end,
                limits=acquisition_limits,
                cancelled=cancelled,
                on_progress=acquisition_progress,
            )

            _check_cancel(cancelled)

    completed = []

    for side, replay in results:
        emit("analytics", side=side)

        flow = aggressive_flow.calculate_aggressive_flow(
            rows,
            replay.engine.state,
            provider=request.provider,
            source=request.aggressor_source,
            market=request.market,
            symbol=request.symbol,
            cache=cache,
        )

        _check_cancel(cancelled)

        if (
            request.provider == "binance"
            and request.aggressor_source == "aggtrade"
            and replay.engine.state.legs
            and not (flow.get("coverage") or {}).get(
                "covered"
            )
        ):
            raise BacktestExecutionError(
                "AGGREGATE_COVERAGE_NOT_VERIFIED"
            )

        completed.append(
            SideResult(
                side=side,
                replay=replay,
                aggressive_flow=flow,
            )
        )

    emit(
        "complete",
        candle_count=len(rows),
        sides=len(completed),
    )

    return BacktestResult(
        request=request,
        candle_count=len(rows),
        sides=tuple(completed),
        historical_metadata=historical_metadata,
    )
