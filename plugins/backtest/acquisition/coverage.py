"""Portable historical coverage and acquisition coordination.

All intervals use inclusive UTC milliseconds.

Legacy coverage_intervals records are not trusted by this
module. Importing this module creates no files or databases.

Coverage certification is intentionally separate from
archive and REST acquisition.
"""

from __future__ import annotations

import fcntl
import math
import os
import re
import sqlite3
import time

from contextlib import contextmanager, closing
from dataclasses import dataclass

import paths

from . import archive
from . import rest


VERIFICATION_VERSION = 1

TABLE = "portable_verified_coverage"

MAX_TIMESTAMP_MS = (1 << 63) - 2


class AcquisitionBusy(archive.AcquisitionError):
    """Another process owns the historical acquisition lock."""


@dataclass(frozen=True)
class CoverageInterval:
    market: str
    symbol: str
    start_ms: int
    end_ms: int
    source: str
    verification_version: int
    verified_at_ms: int
    evidence_json: str


def _identity(market, symbol):
    if market not in {"spot", "futures"}:
        raise ValueError("INVALID_COVERAGE_MARKET")

    if not isinstance(symbol, str):
        raise ValueError("INVALID_COVERAGE_SYMBOL")

    symbol = symbol.strip().upper()

    if not re.fullmatch(r"[A-Z0-9]{1,40}", symbol):
        raise ValueError("INVALID_COVERAGE_SYMBOL")

    return market, symbol


def _interval(start_ms, end_ms):
    if (
        type(start_ms) is not int
        or type(end_ms) is not int
        or start_ms < 0
        or end_ms < start_ms
        or end_ms > MAX_TIMESTAMP_MS
    ):
        raise ValueError("INVALID_COVERAGE_INTERVAL")

    return start_ms, end_ms


def _check_cancel(cancelled):
    if cancelled is not None and cancelled():
        raise archive.AcquisitionCancelled(
            "COVERAGE_CANCELLED"
        )


def acquisition_lock_path():
    return paths.validate_local_path(
        paths.goldenfib_data_dir()
        / "acquisition.lock"
    )


@contextmanager
def acquisition_lock(
    *,
    timeout=0.0,
    poll_s=0.1,
    cancelled=None,
):
    """Acquire one persistent lock per installation.

    The default is fail-fast. A bounded waiting period
    may be explicitly requested.

    Never unlink or replace the lock file.
    """
    if (
        not math.isfinite(timeout)
        or timeout < 0
        or not math.isfinite(poll_s)
        or poll_s <= 0
    ):
        raise ValueError("INVALID_LOCK_LIMIT")

    _check_cancel(cancelled)

    deadline = time.monotonic() + timeout

    fd = paths.open_private_lock(
        acquisition_lock_path()
    )

    acquired = False

    try:
        while True:
            _check_cancel(cancelled)

            try:
                fcntl.flock(
                    fd,
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )

                acquired = True
                break

            except BlockingIOError:
                remaining = deadline - time.monotonic()

                if remaining <= 0:
                    raise AcquisitionBusy(
                        "HISTORICAL_ACQUISITION_BUSY"
                    )

                time.sleep(
                    min(poll_s, remaining)
                )

        _check_cancel(cancelled)

        yield

    finally:
        try:
            if acquired:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextmanager
def _connect(cache):
    """Open only the installation-local aggregate cache."""

    target = rest._validate_cache_path(cache)

    with closing(
        sqlite3.connect(
            str(target),
            timeout=5.0,
        )
    ) as conn:
        conn.row_factory = sqlite3.Row

        conn.execute(
            "PRAGMA busy_timeout=5000"
        )

        conn.execute(
            "PRAGMA foreign_keys=ON"
        )

        with conn:
            yield conn


def initialize_ledger(cache):
    """Create the independent versioned coverage table.

    This does not certify any interval and does not
    import legacy coverage records.
    """
    with _connect(cache) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS
                portable_verified_coverage (
                    market TEXT NOT NULL
                        CHECK(market IN ('spot','futures')),

                    symbol TEXT NOT NULL,

                    start_ms INTEGER NOT NULL
                        CHECK(start_ms >= 0),

                    end_ms INTEGER NOT NULL
                        CHECK(end_ms >= start_ms),

                    source TEXT NOT NULL
                        CHECK(source IN ('archive','rest')),

                    verification_version INTEGER NOT NULL
                        CHECK(verification_version > 0),

                    verified_at_ms INTEGER NOT NULL,

                    evidence_json TEXT NOT NULL,

                    PRIMARY KEY (
                        market,
                        symbol,
                        start_ms,
                        end_ms,
                        source,
                        verification_version
                    )
                )
            """
        )


def _ledger_exists(conn):
    row = conn.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table'
          AND name = ?
        """,
        (TABLE,),
    ).fetchone()

    return row is not None


def verified_intervals(
    cache,
    market,
    symbol,
    start_ms,
    end_ms,
):
    """Return evidence records overlapping the request.

    Reading an uninitialized ledger returns no coverage.
    It does not create the ledger.
    """
    market, symbol = _identity(market, symbol)

    start_ms, end_ms = _interval(
        start_ms, end_ms
    )

    with _connect(cache) as conn:
        if not _ledger_exists(conn):
            return []

        rows = conn.execute(
            """
            SELECT market, symbol,
                   start_ms, end_ms,
                   source, verification_version,
                   verified_at_ms, evidence_json
            FROM portable_verified_coverage
            WHERE market = ?
              AND symbol = ?
              AND verification_version = ?
              AND start_ms <= ?
              AND end_ms >= ?
            ORDER BY start_ms, end_ms, source
            """,
            (
                market,
                symbol,
                VERIFICATION_VERSION,
                end_ms,
                start_ms,
            ),
        )

        return [
            CoverageInterval(**dict(row))
            for row in rows
        ]


def _iter_missing(
    start_ms,
    end_ms,
    intervals,
):
    """Subtract ordered inclusive coverage intervals."""
    cursor = start_ms

    for left, right in intervals:
        if right < cursor:
            continue

        if left > end_ms:
            break

        if left > cursor:
            yield (
                cursor,
                min(end_ms, left - 1),
            )

        cursor = max(cursor, right + 1)

        if cursor > end_ms:
            return

    if cursor <= end_ms:
        yield cursor, end_ms


def missing_ranges(
    cache,
    market,
    symbol,
    start_ms,
    end_ms,
):
    """Find missing ranges without trusting legacy records."""
    market, symbol = _identity(market, symbol)

    start_ms, end_ms = _interval(
        start_ms, end_ms
    )

    with _connect(cache) as conn:
        if not _ledger_exists(conn):
            return [(start_ms, end_ms)]

        rows = conn.execute(
            """
            SELECT start_ms, end_ms
            FROM portable_verified_coverage
            WHERE market = ?
              AND symbol = ?
              AND verification_version = ?
              AND start_ms <= ?
              AND end_ms >= ?
            ORDER BY start_ms, end_ms
            """,
            (
                market,
                symbol,
                VERIFICATION_VERSION,
                end_ms,
                start_ms,
            ),
        )

        return list(
            _iter_missing(
                start_ms,
                end_ms,
                rows,
            )
        )


def coverage_covers(
    cache,
    market,
    symbol,
    start_ms,
    end_ms,
):
    return not missing_ranges(
        cache,
        market,
        symbol,
        start_ms,
        end_ms,
    )
