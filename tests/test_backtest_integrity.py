"""Regression tests for portable historical integrity."""

import sqlite3
import struct
import zipfile

import pytest

from plugins.backtest.acquisition import (
    archive,
    certify,
    coverage,
)

AcquisitionError = archive.AcquisitionError

from test_backtest_certify import (
    cache,
    acquire_rest,
)


def test_missing_trigger_fails_closed(cache):
    result = acquire_rest(cache)
    certify.certify_acquisition(cache, result)

    args = (
        cache,
        result.market,
        result.symbol,
        result.start_ms,
        result.end_ms,
    )

    assert coverage.coverage_covers(*args)

    with sqlite3.connect(cache.path) as conn:
        conn.execute(
            "DROP TRIGGER portable_coverage_after_delete_v1"
        )

    assert not coverage.coverage_covers(*args)
    assert coverage.verified_intervals(*args) == []

    coverage.initialize_ledger(cache)

    assert not coverage.coverage_covers(*args)

    with sqlite3.connect(cache.path) as conn:
        assert coverage._invalidation_triggers_present(conn)


def test_update_replace_invalidates_displaced_trade(cache):
    result = acquire_rest(cache)
    certify.certify_acquisition(cache, result)

    args = (
        cache,
        result.market,
        result.symbol,
        result.start_ms,
        result.end_ms,
    )

    assert coverage.coverage_covers(*args)

    with sqlite3.connect(cache.path) as conn:
        conn.execute("PRAGMA recursive_triggers=OFF")

        conn.execute(
            """
            INSERT INTO agg_trades (
                market, symbol, agg_trade_id,
                price, quantity,
                first_trade_id, last_trade_id,
                timestamp_ms, buyer_is_maker,
                id_domain, source, inserted_at_ms
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                result.market,
                result.symbol,
                999999,
                "100",
                "1",
                999999,
                999999,
                result.end_ms + 10000,
                0,
                "aggtrade",
                "test",
                0,
            ),
        )

    assert coverage.coverage_covers(*args)

    with sqlite3.connect(cache.path) as conn:
        conn.execute("PRAGMA recursive_triggers=OFF")

        conn.execute(
            """
            UPDATE OR REPLACE agg_trades
            SET agg_trade_id = ?
            WHERE market = ?
              AND symbol = ?
              AND agg_trade_id = ?
            """,
            (
                result.first_trade_id,
                result.market,
                result.symbol,
                999999,
            ),
        )

    assert not coverage.coverage_covers(*args)


def test_zip64_locator_rejected(tmp_path):
    target = tmp_path / "archive.zip"

    with zipfile.ZipFile(target, "w") as z:
        z.writestr("trades.csv", "1,100,1,1,1,1,true\n")

    original = target.read_bytes()
    offset = original.rfind(b"PK\x05\x06")

    assert offset >= 0

    locator = struct.pack(
        "<4sLQL",
        b"PK\x06\x07",
        0,
        0,
        1,
    )

    target.write_bytes(
        original[:offset] + locator + original[offset:]
    )

    with pytest.raises(
        AcquisitionError,
        match="ZIP64_UNSUPPORTED",
    ):
        archive._validate_zip_directory(target)


def test_ordinary_zip_remains_supported(tmp_path):
    target = tmp_path / "archive.zip"

    with zipfile.ZipFile(target, "w") as z:
        z.writestr("trades.csv", "1,100,1,1,1,1,true\n")

    archive._validate_zip_directory(target)
