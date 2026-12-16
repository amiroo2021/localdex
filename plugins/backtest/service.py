"""Installation-local historical backtest service.

No live trading, credentials, Telegram or web server
dependencies are required by this service.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Sequence

import paths


_CACHE_FILES = {
    "binance": "backtest_klines.sqlite",
    "dukascopy": "dukascopy_klines.sqlite",
    "aggtrade": "aggtrades.sqlite",
}


def cache_path(kind: str) -> Path:
    """Resolve a known historical database without creating it."""
    if kind not in _CACHE_FILES:
        raise ValueError("UNKNOWN_BACKTEST_CACHE")

    return paths.validate_local_path(
        paths.goldenfib_data_dir() / _CACHE_FILES[kind]
    )


def prepare_cache_path(kind: str) -> Path:
    """Prepare a private installation-local SQLite database."""
    target = cache_path(kind)

    paths.private_directory(target.parent)

    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = paths.validate_local_path(
            target.with_name(target.name + suffix)
        )

        if sidecar.exists():
            info = sidecar.stat()

            if not stat.S_ISREG(info.st_mode):
                raise ValueError("INVALID_SQLITE_SIDECAR")

            if info.st_nlink != 1:
                raise ValueError("HARDLINK_FILE_REJECTED")

    fd = paths.open_private_lock(target)
    os.close(fd)

    return target


def open_binance_cache():
    from .GoldenFib.goldenfibo.marketdata.kline_cache import (
        KlineCache,
    )

    return KlineCache(prepare_cache_path("binance"))


def open_dukascopy_cache():
    from .GoldenFib.goldenfibo.marketdata.dukascopy_cache import (
        DukascopyKlineCache,
    )

    return DukascopyKlineCache(
        prepare_cache_path("dukascopy")
    )


def open_aggtrade_cache():
    from .GoldenFib.goldenfibo.marketdata.aggtrade_cache import (
        AggTradeCache,
    )

    return AggTradeCache(prepare_cache_path("aggtrade"))


def run_backtest(
    klines: Sequence[Sequence],
    *,
    side,
    percentage,
    symbol: str,
    timeframe: str = "1m",
    mode=None,
    max_candles: int | None = None,
    max_events: int | None = None,
    replay_progress=None,
    check_cancel=None,
):
    """Run the original finite historical replay engine."""
    from .GoldenFib.goldenfibo.backtest import (
        run_finite_backtest,
    )
    from .GoldenFib.goldenfibo.engine.config import (
        OhlcResolveMode,
    )

    if mode is None:
        mode = OhlcResolveMode.LEGACY

    return run_finite_backtest(
        klines,
        side=side,
        percentage=percentage,
        symbol=symbol,
        timeframe=timeframe,
        mode=mode,
        max_candles=max_candles,
        max_events=max_events,
        replay_progress=replay_progress,
        check_cancel=check_cancel,
    )
