"""Portable historical market data interface.

Original provider behavior preserved from GoldenFibo.
No exchange credentials or live trading agents required.
All intervals use UTC milliseconds, end exclusive.
"""
from __future__ import annotations

import urllib.request
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .GoldenFib.goldenfibo.marketdata.kline_cache import KlineCache

from . import service

_SPOT = "https://api.binance.com"
_FUTURES = "https://fapi.binance.com"
_TIMEOUT = 30
_BACKTEST_TIMEFRAME = "1m"
_BACKTEST_REFRESH_TAIL_MS = 0


def _dukascopy_artifact_url(instrument: str, day, side: str) -> str:
    month0 = int(day.month) - 1
    return f"https://datafeed.dukascopy.com/datafeed/{instrument.upper()}/{day.year}/{month0:02d}/{day.day:02d}/{side.upper()}_candles_min_1.bi5"


def _fetch_dukascopy_artifact(instrument: str, day, side: str) -> bytes:
    url = _dukascopy_artifact_url(instrument, day, side)
    req = urllib.request.Request(url, headers={"User-Agent": "WebTradeBacktest/1.0"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:  # noqa: S310 public HTTPS datafeed
        return resp.read()


def _fetch_klines(symbol: str, market: str, start_ms: int, end_ms: int, *, cache: KlineCache, on_progress=None):
    from .GoldenFib.goldenfibo.marketdata.kline_cache import (
        CachePolicy, fetch_range_cached,
    )
    source_market = "futures" if market == "futures" else "spot"
    if on_progress:
        on_progress(
            {
                "stage": "download",
                "bars_done": 0,
                "bars_est": max(1, (int(end_ms) - int(start_ms)) // 60_000),
                "stats": {"path": str(cache.path), "bars_total": 0},
                "detail": "Loading cached candles",
            }
        )
    base_url = _FUTURES if source_market == "futures" else _SPOT
    result = fetch_range_cached(
        symbol,
        _BACKTEST_TIMEFRAME,
        int(start_ms),
        int(end_ms),
        cache=cache,
        policy=CachePolicy.AUTO,
        refresh_tail_ms=_BACKTEST_REFRESH_TAIL_MS,
        base_url=base_url,
        fetch=None,
        sleep_s=0.015,
        closed_only_before_ms=int(end_ms),
        market=source_market,
        on_progress=on_progress,
    )
    return result.klines


def _validate_interval(start_ms, end_ms):
    if type(start_ms) is not int:
        raise ValueError("start_ms must be an integer")
    if type(end_ms) is not int:
        raise ValueError("end_ms must be an integer")
    if start_ms < 0 or end_ms <= start_ms:
        raise ValueError("Invalid historical interval")


def fetch_binance(
    symbol,
    market,
    start_ms,
    end_ms,
    *,
    on_progress=None,
):
    """Fetch historical Binance candles using the portable cache."""
    _validate_interval(start_ms, end_ms)

    if market not in {"spot", "futures"}:
        raise ValueError("Unsupported Binance market")

    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("Symbol required")

    cache = service.open_binance_cache()

    return _fetch_klines(
        symbol.strip().upper(),
        market,
        start_ms,
        end_ms,
        cache=cache,
        on_progress=on_progress,
    )


def fetch_dukascopy(
    instrument,
    price_side,
    start_ms,
    end_ms,
    *,
    on_progress=None,
):
    """Fetch historical Dukascopy BID or ASK candles."""
    _validate_interval(start_ms, end_ms)

    if price_side not in {"bid", "ask"}:
        raise ValueError("Unsupported price side")

    if not isinstance(instrument, str) or not instrument.strip():
        raise ValueError("Instrument required")

    from .GoldenFib.goldenfibo.marketdata.dukascopy_provider import (
        DukascopyProvider,
    )
    from .GoldenFib.goldenfibo.marketdata.historical import (
        HistoricalRequest,
    )

    cache = service.open_dukascopy_cache()

    provider = DukascopyProvider(
        cache,
        fetch_artifact=_fetch_dukascopy_artifact,
        refresh_tail_days=0,
    )

    return provider.fetch_range(
        HistoricalRequest(
            instrument.strip().upper(),
            start_ms,
            end_ms,
            price_side,
        ),
        on_progress=on_progress,
    )
