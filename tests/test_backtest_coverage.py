"""Offline qualification of portable coverage coordination."""

import json
import os
import sqlite3
import subprocess
import sys
import time

from contextlib import closing
from pathlib import Path

import pytest

import paths

from plugins.backtest import service
from plugins.backtest.acquisition import coverage as c
from plugins.backtest.acquisition.archive import (
    AcquisitionCancelled,
)


MARKET = "spot"
SYMBOL = "BTCUSDT"
START = 1735689600000
END = START + 999


@pytest.fixture
def root(tmp_path, monkeypatch):
    target = tmp_path / "arbitrary-dex-installation"
    target.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: target,
    )

    return target


@pytest.fixture
def cache(root):
    return service.open_aggtrade_cache()


def seed(
    cache,
    start=START,
    end=END,
    *,
    market=MARKET,
    symbol=SYMBOL,
    source="archive",
    version=c.VERIFICATION_VERSION,
):
    """Synthetic ledger fixture, not production certification."""

    c.initialize_ledger(cache)

    with closing(
        sqlite3.connect(str(cache.path))
    ) as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO portable_verified_coverage (
                    market, symbol,
                    start_ms, end_ms,
                    source, verification_version,
                    verified_at_ms, evidence_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    market,
                    symbol,
                    start,
                    end,
                    source,
                    version,
                    int(time.time() * 1000),
                    json.dumps({"synthetic": True}),
                ),
            )


def missing(cache, start=START, end=END):
    return c.missing_ranges(
        cache, MARKET, SYMBOL, start, end
    )


def covered(cache, start=START, end=END):
    return c.coverage_covers(
        cache, MARKET, SYMBOL, start, end
    )


def table_exists(cache):
    with closing(
        sqlite3.connect(str(cache.path))
    ) as conn:
        return conn.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type='table' AND name=?
            """,
            (c.TABLE,),
        ).fetchone() is not None


def test_read_uninitialized_ledger(cache):
    assert not table_exists(cache)
    assert missing(cache) == [(START, END)]
    assert not covered(cache)

    assert c.verified_intervals(
        cache, MARKET, SYMBOL, START, END
    ) == []

    assert not table_exists(cache)


def test_initialize_idempotent(cache):
    c.initialize_ledger(cache)
    c.initialize_ledger(cache)

    assert table_exists(cache)
    assert missing(cache) == [(START, END)]


def test_legacy_coverage_not_trusted(cache):
    cache.record_coverage(
        MARKET, SYMBOL, START, END,
        source="legacy",
    )

    assert cache.coverage_covers(
        MARKET, SYMBOL, START, END
    )

    assert not covered(cache)

    c.initialize_ledger(cache)

    assert not covered(cache)
    assert missing(cache) == [(START, END)]

    assert cache.coverage_covers(
        MARKET, SYMBOL, START, END
    )


def test_complete_interval(cache):
    seed(cache)

    assert covered(cache)
    assert missing(cache) == []


def test_adjacent_intervals(cache):
    seed(cache, START, START + 499)
    seed(cache, START + 500, END)

    assert covered(cache)


def test_overlapping_intervals(cache):
    seed(cache, START, START + 600)
    seed(cache, START + 300, END)

    assert covered(cache)


def test_nested_intervals(cache):
    seed(cache, START, END)
    seed(cache, START + 100, START + 200)

    assert covered(cache)


def test_single_millisecond_gap(cache):
    seed(cache, START, START + 499)
    seed(cache, START + 501, END)

    assert missing(cache) == [
        (START + 500, START + 500)
    ]


def test_missing_prefix_and_suffix(cache):
    seed(cache, START + 100, END - 100)

    assert missing(cache) == [
        (START, START + 99),
        (END - 99, END),
    ]


def test_multiple_gaps(cache):
    seed(cache, START + 100, START + 199)
    seed(cache, START + 400, START + 599)

    assert missing(cache) == [
        (START, START + 99),
        (START + 200, START + 399),
        (START + 600, END),
    ]


def test_coverage_outside_request(cache):
    seed(cache, START - 1000, START - 1)
    seed(cache, END + 1, END + 1000)

    assert missing(cache) == [(START, END)]


def test_coverage_extends_beyond_request(cache):
    seed(cache, START - 1000, END + 1000)

    assert covered(cache)


def test_single_millisecond_request(cache):
    seed(cache, START, START)

    assert covered(cache, START, START)

    assert missing(
        cache, START + 1, START + 1
    ) == [(START + 1, START + 1)]


def test_market_isolation(cache):
    seed(cache, market="futures")

    assert not covered(cache)


def test_symbol_isolation(cache):
    seed(cache, symbol="ETHUSDT")

    assert not covered(cache)


def test_version_isolation(cache):
    seed(
        cache,
        version=c.VERIFICATION_VERSION + 1,
    )

    assert not covered(cache)


def test_source_evidence_preserved(cache):
    seed(cache, source="archive")
    seed(cache, source="rest")

    intervals = c.verified_intervals(
        cache, MARKET, SYMBOL, START, END
    )

    assert len(intervals) == 2

    assert {
        item.source for item in intervals
    } == {"archive", "rest"}

    assert all(
        json.loads(item.evidence_json)
        == {"synthetic": True}
        for item in intervals
    )


def test_symbol_normalization(cache):
    seed(cache)

    assert c.coverage_covers(
        cache, "spot", " btcusdt ",
        START, END,
    )


@pytest.mark.parametrize(
    "start,end",
    [
        (-1, END),
        (END, START),
        (True, END),
        (START, False),
        (float(START), END),
        (START, 1 << 63),
    ],
)
def test_invalid_interval(cache, start, end):
    with pytest.raises(
        ValueError,
        match="INVALID_COVERAGE_INTERVAL",
    ):
        missing(cache, start, end)


@pytest.mark.parametrize(
    "market,symbol",
    [
        ("unknown", SYMBOL),
        ("spot", ""),
        ("spot", "../BTCUSDT"),
        ("spot", None),
        ("spot", "BTC USDT"),
    ],
)
def test_invalid_identity(cache, market, symbol):
    with pytest.raises(ValueError):
        c.missing_ranges(
            cache, market, symbol,
            START, END,
        )


def test_lock_path_is_portable(root):
    expected = (
        root
        / "plugins"
        / "backtest"
        / "GoldenFib"
        / "data"
        / "acquisition.lock"
    )

    assert c.acquisition_lock_path() == expected
    assert not expected.exists()


def test_lock_is_private_and_persistent(root):
    target = c.acquisition_lock_path()

    with c.acquisition_lock():
        assert target.is_file()
        assert target.stat().st_mode & 0o777 == 0o600

        inode = target.stat().st_ino

    assert target.exists()

    with c.acquisition_lock():
        assert target.stat().st_ino == inode


def test_nested_lock_is_busy(root):
    with c.acquisition_lock():
        with pytest.raises(
            c.AcquisitionBusy,
            match="HISTORICAL_ACQUISITION_BUSY",
        ):
            with c.acquisition_lock():
                pytest.fail("Second lock acquired")


def test_lock_released_after_exception(root):
    with pytest.raises(RuntimeError):
        with c.acquisition_lock():
            raise RuntimeError("synthetic failure")

    with c.acquisition_lock():
        pass


def test_lock_wait_timeout(root):
    with c.acquisition_lock():
        started = time.monotonic()

        with pytest.raises(c.AcquisitionBusy):
            with c.acquisition_lock(
                timeout=0.15,
                poll_s=0.02,
            ):
                pytest.fail("Second lock acquired")

        elapsed = time.monotonic() - started

        assert elapsed >= 0.12
        assert elapsed < 3


def test_cancel_before_lock_creation(root):
    with pytest.raises(AcquisitionCancelled):
        with c.acquisition_lock(
            cancelled=lambda: True,
        ):
            pytest.fail("Cancelled lock acquired")

    assert not c.acquisition_lock_path().exists()


def test_cancel_while_waiting(root):
    with c.acquisition_lock():
        started = time.monotonic()

        with pytest.raises(AcquisitionCancelled):
            with c.acquisition_lock(
                timeout=3,
                poll_s=0.02,
                cancelled=lambda: (
                    time.monotonic() - started > 0.1
                ),
            ):
                pytest.fail("Cancelled lock acquired")


@pytest.mark.parametrize(
    "options",
    [
        {"timeout": -1},
        {"timeout": float("inf")},
        {"poll_s": 0},
        {"poll_s": float("nan")},
    ],
)
def test_invalid_lock_limits(root, options):
    with pytest.raises(
        ValueError,
        match="INVALID_LOCK_LIMIT",
    ):
        with c.acquisition_lock(**options):
            pytest.fail("Invalid lock acquired")


def test_symlink_lock_rejected(root, tmp_path):
    target = c.acquisition_lock_path()

    target.parent.mkdir(parents=True)

    outside = tmp_path / "foreign-lock"
    outside.touch()

    target.symlink_to(outside)

    with pytest.raises(
        (ValueError, OSError)
    ):
        with c.acquisition_lock():
            pytest.fail("Unsafe lock acquired")


def test_hardlinked_lock_rejected(root):
    target = c.acquisition_lock_path()

    with c.acquisition_lock():
        pass

    os.link(
        target,
        target.with_name("second-lock"),
    )

    with pytest.raises(
        (ValueError, OSError)
    ):
        with c.acquisition_lock():
            pytest.fail("Unsafe lock acquired")


def test_independent_installations(
    root, tmp_path, monkeypatch
):
    second = tmp_path / "another-dex"
    second.mkdir()

    with c.acquisition_lock():
        first_lock = c.acquisition_lock_path()

        monkeypatch.setattr(
            paths,
            "installation_root",
            lambda: second,
        )

        with c.acquisition_lock():
            second_lock = c.acquisition_lock_path()

            assert second_lock != first_lock
            assert second_lock.exists()


CHILD_CODE = """
import sys
import time
from pathlib import Path

import paths
from plugins.backtest.acquisition import coverage

root = Path(sys.argv[1])
paths.installation_root = lambda: root

with coverage.acquisition_lock():
    print("LOCK_ACQUIRED", flush=True)
    time.sleep(60)
"""


def test_cross_process_lock_and_crash_recovery(root):
    import select

    child = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-c",
            CHILD_CODE,
            str(root),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    try:
        ready, _, _ = select.select(
            [child.stdout], [], [], 10
        )

        assert ready, "Child lock timeout"

        assert child.stdout.readline().strip() == (
            "LOCK_ACQUIRED"
        )

        with pytest.raises(c.AcquisitionBusy):
            with c.acquisition_lock():
                pytest.fail("Cross-process lock acquired")

        child.kill()
        child.wait(timeout=5)

        with c.acquisition_lock(timeout=1):
            pass

    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)

        child.stdout.close()
        child.stderr.close()


def test_import_creates_no_storage(root):
    code = """
import sys
from pathlib import Path
import paths

root = Path(sys.argv[1])
paths.installation_root = lambda: root

from plugins.backtest.acquisition import coverage

assert not list(root.iterdir())

assert not any(
    name.startswith("plugins.trade")
    for name in sys.modules
)

assert not any(
    "goldenfibo" in name.lower()
    for name in sys.modules
)
"""

    subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            str(root),
        ],
        check=True,
        timeout=10,
    )

    assert not list(root.iterdir())
