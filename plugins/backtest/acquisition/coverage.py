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
        conn.execute("BEGIN IMMEDIATE")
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
        if not _invalidation_triggers_present(conn):
            conn.execute(
                "DELETE FROM portable_verified_coverage"
            )

        _install_invalidation_triggers(conn)




_REQUIRED_TRIGGERS = frozenset({
    "portable_coverage_after_insert_v1",
    "portable_coverage_after_delete_v1",
    "portable_coverage_after_update_v1",
    "portable_coverage_before_replace_v1",
    "portable_coverage_before_update_replace_v1",
})


def _invalidation_triggers_present(conn):
    names = {
        row[0]
        for row in conn.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'trigger'
              AND tbl_name = 'agg_trades'
            """
        )
    }

    return _REQUIRED_TRIGGERS <= names


def _install_invalidation_triggers(conn):
    """Invalidate evidence when its underlying records change.

    Triggers participate in the originating SQLite transaction.
    Both aggregate and raw trade mutations are considered.
    """

    def invalidate(row):
        return f"""
            DELETE FROM portable_verified_coverage
            WHERE market = {row}.market
              AND symbol = {row}.symbol
              AND start_ms <= {row}.timestamp_ms
              AND end_ms >= {row}.timestamp_ms;
        """

    conn.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS
            portable_coverage_after_insert_v1
        AFTER INSERT ON agg_trades
        BEGIN
            {invalidate("NEW")}
        END
        """
    )

    conn.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS
            portable_coverage_after_delete_v1
        AFTER DELETE ON agg_trades
        BEGIN
            {invalidate("OLD")}
        END
        """
    )

    conn.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS
            portable_coverage_after_update_v1
        AFTER UPDATE ON agg_trades
        BEGIN
            {invalidate("OLD")}
            {invalidate("NEW")}
        END
        """
    )

    # SQLite REPLACE may suppress delete triggers when
    # recursive_triggers is disabled. Protect the original
    # record's interval before a conflicting insertion.
    #
    # Identical duplicate insertions do not invalidate.
    # Conflicting duplicates conservatively invalidate
    # the existing interval even if the insert is ignored.

    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS
            portable_coverage_before_replace_v1
        BEFORE INSERT ON agg_trades
        BEGIN
            DELETE FROM portable_verified_coverage
            WHERE EXISTS (
                SELECT 1
                FROM agg_trades AS existing
                WHERE existing.market = NEW.market
                  AND existing.symbol = NEW.symbol
                  AND existing.agg_trade_id = NEW.agg_trade_id
                  AND existing.market =
                      portable_verified_coverage.market
                  AND existing.symbol =
                      portable_verified_coverage.symbol
                  AND existing.timestamp_ms BETWEEN
                      portable_verified_coverage.start_ms
                      AND portable_verified_coverage.end_ms
                  AND (
                      existing.timestamp_ms IS NOT NEW.timestamp_ms
                      OR existing.price IS NOT NEW.price
                      OR existing.quantity IS NOT NEW.quantity
                      OR existing.first_trade_id IS NOT NEW.first_trade_id
                      OR existing.last_trade_id IS NOT NEW.last_trade_id
                      OR existing.buyer_is_maker IS NOT NEW.buyer_is_maker
                      OR existing.id_domain IS NOT NEW.id_domain
                  )
            );
        END
        """
    )



    # UPDATE OR REPLACE may silently delete the row
    # occupying the destination primary key.
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS
            portable_coverage_before_update_replace_v1
        BEFORE UPDATE ON agg_trades
        WHEN OLD.market IS NOT NEW.market
          OR OLD.symbol IS NOT NEW.symbol
          OR OLD.agg_trade_id IS NOT NEW.agg_trade_id
        BEGIN
            DELETE FROM portable_verified_coverage
            WHERE EXISTS (
                SELECT 1
                FROM agg_trades AS existing
                WHERE existing.market = NEW.market
                  AND existing.symbol = NEW.symbol
                  AND existing.agg_trade_id = NEW.agg_trade_id
                  AND existing.market =
                      portable_verified_coverage.market
                  AND existing.symbol =
                      portable_verified_coverage.symbol
                  AND existing.timestamp_ms BETWEEN
                      portable_verified_coverage.start_ms
                      AND portable_verified_coverage.end_ms
            );
        END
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

    return (
        row is not None
        and _invalidation_triggers_present(conn)
    )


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
    """Find missing certified intervals."""
    with _connect(cache) as conn:
        return missing_ranges_on_connection(
            conn, market, symbol, start_ms, end_ms
        )


def missing_ranges_on_connection(
    conn,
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



def coverage_covers_on_connection(
    conn,
    market,
    symbol,
    start_ms,
    end_ms,
):
    """Check certified coverage in the caller's snapshot."""
    return not missing_ranges_on_connection(
        conn, market, symbol, start_ms, end_ms
    )


@contextmanager
def analytics_snapshot(cache):
    """Own one read-only SQLite snapshot for historical analytics.

    No acquisition, certification or ledger initialization
    is performed inside this context.
    """
    with _connect(cache) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            if conn.in_transaction:
                conn.rollback()
