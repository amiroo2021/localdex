"""Portable backtest service regression tests."""

import importlib
import sqlite3
import stat

import pytest

import paths
from plugins.backtest import service


@pytest.fixture
def portable_root(tmp_path, monkeypatch):
    root = tmp_path / "arbitrary-portable-name"
    root.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: root
    )

    return root


def test_cache_paths_are_portable(portable_root):
    base = (
        portable_root
        / "plugins/backtest/GoldenFib/data"
    )

    assert service.cache_path("binance") == (
        base / "backtest_klines.sqlite"
    )

    assert service.cache_path("dukascopy") == (
        base / "dukascopy_klines.sqlite"
    )

    assert service.cache_path("aggtrade") == (
        base / "aggtrades.sqlite"
    )

    assert not base.exists()


def test_unknown_cache_rejected(portable_root):
    with pytest.raises(ValueError):
        service.cache_path("../outside")


@pytest.mark.parametrize(
    "kind,factory,table",
    [
        (
            "binance",
            service.open_binance_cache,
            "candles",
        ),
        (
            "dukascopy",
            service.open_dukascopy_cache,
            "coverage_days",
        ),
        (
            "aggtrade",
            service.open_aggtrade_cache,
            "agg_trades",
        ),
    ],
)
def test_real_sqlite_cache(
    portable_root, kind, factory, table
):
    cache = factory()
    target = service.cache_path(kind)

    assert cache.path == target
    assert target.is_file()

    assert stat.S_IMODE(
        target.stat().st_mode
    ) == 0o600

    with sqlite3.connect(target) as db:
        result = db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name=?",
            (table,),
        ).fetchone()

    assert result == (table,)


def test_symlink_database_rejected(portable_root):
    target = service.cache_path("binance")
    target.parent.mkdir(parents=True)

    outside = portable_root.parent / "outside.sqlite"
    outside.write_bytes(b"untouched")

    target.symlink_to(outside)

    with pytest.raises(ValueError):
        service.open_binance_cache()

    assert outside.read_bytes() == b"untouched"


def test_hardlink_database_rejected(portable_root):
    target = service.cache_path("binance")
    target.parent.mkdir(parents=True)

    outside = portable_root.parent / "outside.sqlite"
    outside.write_bytes(b"untouched")

    target.hardlink_to(outside)

    with pytest.raises(ValueError):
        service.open_binance_cache()

    assert outside.read_bytes() == b"untouched"


def test_symlink_sidecar_rejected(portable_root):
    target = service.cache_path("binance")
    target.parent.mkdir(parents=True)

    outside = portable_root.parent / "outside.sqlite"
    outside.write_bytes(b"untouched")

    target.with_name(
        target.name + "-wal"
    ).symlink_to(outside)

    with pytest.raises(ValueError):
        service.open_binance_cache()

    assert outside.read_bytes() == b"untouched"


def test_engine_import():
    module = importlib.import_module(
        "plugins.backtest.GoldenFib.goldenfibo.backtest"
    )

    assert callable(module.run_finite_backtest)


def test_replay_delegates_to_original_engine(monkeypatch):
    module = importlib.import_module(
        "plugins.backtest.GoldenFib.goldenfibo.backtest"
    )

    expected = object()
    captured = {}

    def replay(rows, **kwargs):
        captured["rows"] = rows
        captured.update(kwargs)
        return expected

    monkeypatch.setattr(
        module, "run_finite_backtest", replay
    )

    rows = [[123, "100", "101", "99", "100"]]

    result = service.run_backtest(
        rows,
        side="BUY",
        percentage="0.001",
        symbol="BTCUSDT",
    )

    assert result is expected
    assert captured["rows"] is rows
    assert captured["side"] == "BUY"
    assert captured["percentage"] == "0.001"
    assert captured["symbol"] == "BTCUSDT"
    assert captured["timeframe"] == "1m"
