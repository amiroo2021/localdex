"""Portable shared backtest execution contracts."""

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from plugins.backtest import execution as e
from plugins.backtest.acquisition import orchestrator


START = 1735689600000
END = START + 180000
DAY = 86400000


def request(**changes):
    base = e.BacktestRequest(
        provider="binance",
        symbol="BTCUSDT",
        side="BUY",
        percentage=Decimal("0.1"),
        start_ms=START,
        end_ms=END,
    )
    return replace(base, **changes)


def candles(start=START, count=3):
    return [
        [
            start + i * 60000,
            "100", "101", "99", "100",
            "10",
            start + (i + 1) * 60000 - 1,
            "1000", 10, "6", "600", "0",
        ]
        for i in range(count)
    ]


@pytest.fixture
def backend(monkeypatch):
    calls = []
    rows = candles()
    cache = object()

    def fetch(symbol, market, start, end, **kwargs):
        calls.append(("fetch", symbol, market, start, end))
        return rows

    def replay(klines, **kwargs):
        calls.append(("replay", kwargs["side"]))

        state = SimpleNamespace(
            symbol=kwargs["symbol"],
            legs=[SimpleNamespace(ts_ms=START)],
        )

        return SimpleNamespace(
            bars_processed=len(klines),
            engine=SimpleNamespace(state=state),
        )

    def acquire(cache_arg, market, symbol, start, end, **kwargs):
        assert cache_arg is cache
        calls.append(
            ("acquire", market, symbol, start, end)
        )

    def flow(klines, state, **kwargs):
        calls.append(("flow", kwargs["source"]))

        return {
            "status": "COMPLETE",
            "source": kwargs["source"],
            "coverage": {"covered": True},
        }

    monkeypatch.setattr(
        e.historical, "fetch_binance", fetch
    )

    monkeypatch.setattr(
        e.service, "run_backtest", replay
    )

    monkeypatch.setattr(
        e.service, "open_aggtrade_cache", lambda: cache
    )

    monkeypatch.setattr(
        orchestrator, "ensure_verified_coverage", acquire
    )

    monkeypatch.setattr(
        e.aggressive_flow,
        "calculate_aggressive_flow",
        flow,
    )

    monkeypatch.setattr(
        e.aggressive_flow,
        "_active_ladder_start_ts",
        lambda state: state.legs[0].ts_ms,
    )

    monkeypatch.setattr(
        e.aggressive_flow,
        "_active_step_start_ts",
        lambda state: state.legs[-1].ts_ms,
    )

    return SimpleNamespace(
        calls=calls,
        rows=rows,
        cache=cache,
    )


@pytest.mark.parametrize("changes", [
    {"provider": "unknown"},
    {"market": "unknown"},
    {"price_side": "unknown"},
    {"aggressor_source": "unknown"},
    {"symbol": ""},
    {"symbol": "../BTC"},
    {"symbol": None},
    {"side": "LONG"},
    {"side": None},
    {"percentage": "NaN"},
    {"percentage": "Infinity"},
    {"percentage": "0"},
    {"percentage": "-1"},
    {"percentage": "100"},
    {"percentage": "invalid"},
    {"start_ms": True},
    {"end_ms": False},
    {"start_ms": -60000},
    {"end_ms": START},
    {"start_ms": START + 1},
    {"end_ms": END + 1},
    {"start_ms": START - 731 * 86400000},
    {
        "provider": "dukascopy",
        "aggressor_source": "aggtrade",
    },
])
def test_invalid_request_before_io(
    changes, backend
):
    with pytest.raises(ValueError):
        e.execute_backtest(request(**changes))

    assert backend.calls == []


def test_normalization():
    result = e.validate_request(
        request(
            symbol=" btcusdt ",
            side="both",
            percentage="0.001",
        )
    )

    assert result.symbol == "BTCUSDT"
    assert result.side == "BOTH"
    assert result.percentage == Decimal("0.001")


def test_future_interval_rejected():
    with pytest.raises(
        ValueError,
        match="HISTORICAL_INTERVAL_NOT_CLOSED",
    ):
        e.validate_request(
            request(),
            now_ms=END - 1,
        )


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_single_side(side, backend):
    result = e.execute_backtest(request(side=side))

    assert result.candle_count == 3
    assert len(result.sides) == 1
    assert result.sides[0].side == side

    assert backend.calls == [
        ("fetch", "BTCUSDT", "spot", START, END),
        ("replay", side),
        ("flow", "candle"),
    ]


def test_both_fetches_once(backend):
    result = e.execute_backtest(
        request(side="BOTH")
    )

    assert tuple(
        x.side for x in result.sides
    ) == ("BUY", "SELL")

    assert backend.calls == [
        ("fetch", "BTCUSDT", "spot", START, END),
        ("replay", "BUY"),
        ("replay", "SELL"),
        ("flow", "candle"),
        ("flow", "candle"),
    ]


def test_aggtrade_acquired_after_replay(backend):
    result = e.execute_backtest(
        request(
            side="BOTH",
            market="futures",
            aggressor_source="aggtrade",
        )
    )

    assert len(result.sides) == 2

    assert backend.calls == [
        ("fetch", "BTCUSDT", "futures", START, END),
        ("replay", "BUY"),
        ("replay", "SELL"),
        (
            "acquire", "futures", "BTCUSDT",
            START, END - 1,
        ),
        ("flow", "aggtrade"),
        ("flow", "aggtrade"),
    ]


def test_aggtrade_uses_active_interval(
    backend, monkeypatch
):
    monkeypatch.setattr(
        e.aggressive_flow,
        "_active_ladder_start_ts",
        lambda state: START + 60000,
    )

    monkeypatch.setattr(
        e.aggressive_flow,
        "_active_step_start_ts",
        lambda state: START + 120000,
    )

    e.execute_backtest(
        request(aggressor_source="aggtrade")
    )

    assert (
        "acquire", "spot", "BTCUSDT",
        START + 60000, END - 1,
    ) in backend.calls


def test_unverified_aggregate_rejected(
    backend, monkeypatch
):
    monkeypatch.setattr(
        e.aggressive_flow,
        "calculate_aggressive_flow",
        lambda *args, **kwargs: {
            "coverage": {"covered": False},
        },
    )

    with pytest.raises(
        e.BacktestExecutionError,
        match="AGGREGATE_COVERAGE_NOT_VERIFIED",
    ):
        e.execute_backtest(
            request(aggressor_source="aggtrade")
        )


@pytest.mark.parametrize("kind", [
    "empty",
    "missing_first",
    "missing_last",
    "missing_middle",
    "duplicate",
    "reversed",
    "outside",
    "short_row",
])
def test_invalid_candle_coverage(kind, backend):
    rows = backend.rows

    if kind == "empty":
        rows.clear()
    elif kind == "missing_first":
        rows.pop(0)
    elif kind == "missing_last":
        rows.pop()
    elif kind == "missing_middle":
        rows.pop(1)
    elif kind == "duplicate":
        rows[1] = rows[0]
    elif kind == "reversed":
        rows.reverse()
    elif kind == "outside":
        rows[0][0] = START - 60000
    elif kind == "short_row":
        rows[0] = [START, "100"]

    with pytest.raises(e.BacktestExecutionError):
        e.execute_backtest(request())

    assert not any(
        call[0] == "replay"
        for call in backend.calls
    )


def test_dukascopy_returns_list(
    backend, monkeypatch
):
    calls = backend.calls

    def fetch(symbol, price_side, start, end, **kwargs):
        calls.append(
            ("dukascopy", symbol, price_side, start, end)
        )
        return candles()

    monkeypatch.setattr(
        e.historical, "fetch_dukascopy", fetch
    )

    result = e.execute_backtest(
        request(
            provider="dukascopy",
            symbol="XAUUSD",
            price_side="ask",
            end_ms=START + DAY,
        )
    )

    assert result.candle_count == 3

    assert calls[0] == (
        "dukascopy", "XAUUSD", "ask",
        START, START + DAY,
    )

    assert not any(
        call[0] == "acquire"
        for call in calls
    )


def test_dukascopy_partial_day_rejected(backend):
    with pytest.raises(
        ValueError,
        match="DUKASCOPY_REQUIRES_UTC_DAY_INTERVAL",
    ):
        e.execute_backtest(
            request(provider="dukascopy")
        )

    assert backend.calls == []


def test_pre_cancelled(backend):
    with pytest.raises(e.AcquisitionCancelled):
        e.execute_backtest(
            request(),
            cancelled=lambda: True,
        )

    assert backend.calls == []


def test_cancel_before_second_replay(backend):
    cancelled = False

    def progress(payload):
        nonlocal cancelled

        if (
            payload["stage"] == "replay"
            and payload.get("side") == "SELL"
        ):
            cancelled = True

    with pytest.raises(e.AcquisitionCancelled):
        e.execute_backtest(
            request(side="BOTH"),
            cancelled=lambda: cancelled,
            on_progress=progress,
        )

    assert ("replay", "BUY") in backend.calls
    assert ("replay", "SELL") not in backend.calls


def test_busy_execution_rejected(backend):
    assert e._EXECUTION_LOCK.acquire(blocking=False)

    try:
        with pytest.raises(e.BacktestBusy):
            e.execute_backtest(request())
    finally:
        e._EXECUTION_LOCK.release()

    assert backend.calls == []


def test_lock_released_after_failure(
    backend, monkeypatch
):
    original = e.historical.fetch_binance

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic provider failure")

    monkeypatch.setattr(
        e.historical, "fetch_binance", fail
    )

    with pytest.raises(RuntimeError):
        e.execute_backtest(request())

    monkeypatch.setattr(
        e.historical, "fetch_binance", original
    )

    result = e.execute_backtest(request())

    assert result.candle_count == 3


def test_progress_contract(backend):
    events = []

    e.execute_backtest(
        request(),
        on_progress=events.append,
    )

    assert [x["stage"] for x in events] == [
        "starting",
        "historical_ready",
        "replay",
        "analytics",
        "complete",
    ]


def test_incomplete_engine_rejected(
    backend, monkeypatch
):
    monkeypatch.setattr(
        e.service,
        "run_backtest",
        lambda *args, **kwargs: SimpleNamespace(
            bars_processed=1,
        ),
    )

    with pytest.raises(
        e.BacktestExecutionError,
        match="INCOMPLETE_ENGINE_REPLAY",
    ):
        e.execute_backtest(request())


def test_real_engine_candle_execution(
    monkeypatch,
):
    rows = candles()

    monkeypatch.setattr(
        e.historical,
        "fetch_binance",
        lambda *args, **kwargs: rows,
    )

    result = e.execute_backtest(
        request(side="BOTH")
    )

    assert result.candle_count == 3
    assert len(result.sides) == 2

    for side in result.sides:
        assert side.replay.bars_processed == 3
        assert side.replay.engine.state.symbol == "BTCUSDT"
        assert side.aggressive_flow["source"] == "candle"


def test_real_engine_dukascopy_execution(
    monkeypatch,
):
    rows = candles()

    monkeypatch.setattr(
        e.historical,
        "fetch_dukascopy",
        lambda *args, **kwargs: rows,
    )

    result = e.execute_backtest(
        request(
            provider="dukascopy",
            symbol="XAUUSD",
            end_ms=START + DAY,
        )
    )

    assert result.candle_count == 3
    assert len(result.sides) == 1

    assert (
        result.sides[0].replay.engine.state.symbol
        == "XAUUSD"
    )

    assert (
        result.sides[0].aggressive_flow["provider"]
        == "dukascopy"
    )
