"""Offline qualification of atomic historical certification."""

import json
import sqlite3

from contextlib import closing
from dataclasses import replace

import pytest

from plugins.backtest.acquisition import certify as c
from plugins.backtest.acquisition import coverage
from plugins.backtest.acquisition import reconcile
from plugins.backtest.acquisition.archive import (
    AcquisitionError,
    AcquisitionCancelled,
)

import test_backtest_archive as archive_tests
import test_backtest_rest as rest_tests


@pytest.fixture
def cache(tmp_path, monkeypatch):
    import paths
    from plugins.backtest import service

    root = tmp_path / "renamed-portable-installation"
    root.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: root,
    )

    return service.open_aggtrade_cache()


def acquire_archive(cache):
    return archive_tests.ingest(cache)


def acquire_rest(cache):
    t = rest_tests

    return t.ingest(
        cache,
        t.FakeHTTP(
            [
                t.trade(10, t.START),
                t.trade(11, t.END),
                t.boundary(12),
            ],
            [
                t.trade(9, t.START - 1),
            ],
        ),
        limits=t.STRICT,
    )


def covered(cache, result):
    return coverage.coverage_covers(
        cache,
        result.market,
        result.symbol,
        result.start_ms,
        result.end_ms,
    )


def ledger_rows(cache):
    with closing(
        sqlite3.connect(str(cache.path))
    ) as conn:
        exists = conn.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type='table'
              AND name='portable_verified_coverage'
            """
        ).fetchone()

        if not exists:
            return []

        return conn.execute(
            """
            SELECT source, evidence_json
            FROM portable_verified_coverage
            """
        ).fetchall()


def mutate(cache, sql, params=()):
    with closing(
        sqlite3.connect(str(cache.path))
    ) as conn:
        with conn:
            conn.execute(sql, params)


@pytest.mark.parametrize(
    "acquire,source",
    [
        (acquire_archive, "archive"),
        (acquire_rest, "rest"),
    ],
)
def test_successful_certification(
    cache, acquire, source
):
    result = acquire(cache)

    assert not covered(cache, result)

    certified = c.certify_acquisition(
        cache, result
    )

    assert certified.source == source
    assert certified.fingerprint == result.fingerprint
    assert certified.start_ms == result.start_ms
    assert certified.end_ms == result.end_ms

    assert covered(cache, result)

    rows = ledger_rows(cache)

    assert len(rows) == 1
    assert rows[0][0] == source

    evidence = json.loads(rows[0][1])

    assert evidence["source"] == source

    assert (
        evidence["reconciled_fingerprint"]["sha256"]
        == result.fingerprint.sha256
    )

    # The independent ledger must not populate
    # the original GoldenFib coverage ledger.
    assert not cache.coverage_covers(
        result.market,
        result.symbol,
        result.start_ms,
        result.end_ms,
    )


def test_empty_rest_interval(cache):
    t = rest_tests

    result = t.ingest(
        cache,
        t.FakeHTTP(
            [t.boundary(10)],
            [t.trade(9, t.START - 1)],
        ),
        limits=t.STRICT,
    )

    assert result.fingerprint.count == 0

    certified = c.certify_acquisition(
        cache, result
    )

    assert certified.fingerprint.count == 0
    assert covered(cache, result)


def test_repeat_certification(cache):
    result = acquire_rest(cache)

    first = c.certify_acquisition(cache, result)
    second = c.certify_acquisition(cache, result)

    assert first.fingerprint == second.fingerprint
    assert len(ledger_rows(cache)) == 1
    assert covered(cache, result)


@pytest.mark.parametrize(
    "changes",
    [
        {"start_boundary_verified": False},
        {"completion_reason": "INCOMPLETE"},
        {"preceding_trade_id": 8},
        {"preceding_timestamp_ms": rest_tests.START},
        {"preceding_trade_id": None},
        {"preceding_timestamp_ms": None},
        {"boundary_trade_id": 13},
        {"boundary_timestamp_ms": rest_tests.END},
        {"first_trade_id": 9},
        {"last_trade_id": 12},
        {"pages": 0},
        {"requests": 0},
        {"parsed_rows": 99},
        {"inserted_rows": 99},
    ],
)
def test_invalid_rest_evidence(cache, changes):
    result = acquire_rest(cache)

    invalid = replace(result, **changes)

    with pytest.raises(AcquisitionError):
        c.certify_acquisition(cache, invalid)

    assert not covered(cache, result)
    assert ledger_rows(cache) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"sha256": "invalid"},
        {"compressed_bytes": 0},
        {"day": "invalid"},
        {"day": "2025-01-02"},
        {"parsed_rows": 0},
        {"inserted_rows": 999999},
    ],
)
def test_invalid_archive_evidence(cache, changes):
    result = acquire_archive(cache)

    with pytest.raises(AcquisitionError):
        c.certify_acquisition(
            cache,
            replace(result, **changes),
        )

    assert not covered(cache, result)
    assert ledger_rows(cache) == []


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM agg_trades WHERE agg_trade_id=10",
        "UPDATE agg_trades SET price='999'",
        "UPDATE agg_trades SET quantity='999'",
        "UPDATE agg_trades SET buyer_is_maker=1",
        "UPDATE agg_trades SET timestamp_ms=timestamp_ms+1 "
        "WHERE agg_trade_id=10",
        "UPDATE agg_trades SET id_domain='raw'",
    ],
)
def test_persisted_mutation_rejected(cache, sql):
    result = acquire_rest(cache)

    mutate(cache, sql)

    with pytest.raises(AcquisitionError):
        c.certify_acquisition(cache, result)

    assert not covered(cache, result)
    assert ledger_rows(cache) == []


def test_additional_trade_rejected(cache):
    result = acquire_rest(cache)

    cache.insert_trades(
        result.market,
        result.symbol,
        [
            {
                "a": 99,
                "p": "100",
                "q": "2",
                "f": 99,
                "l": 99,
                "T": result.end_ms,
                "m": False,
            }
        ],
        source="rest",
    )

    with pytest.raises(
        AcquisitionError,
        match="RECONCILIATION_COUNT_MISMATCH",
    ):
        c.certify_acquisition(cache, result)

    assert not covered(cache, result)


def test_invalid_fingerprint(cache):
    result = acquire_rest(cache)

    invalid = replace(
        result,
        fingerprint=replace(
            result.fingerprint,
            sha256="0" * 64,
        ),
    )

    with pytest.raises(
        AcquisitionError,
        match="RECONCILIATION_FINGERPRINT_MISMATCH",
    ):
        c.certify_acquisition(cache, invalid)

    assert not covered(cache, result)


def test_wrong_identity_rejected(cache):
    result = acquire_rest(cache)

    invalid = replace(
        result,
        symbol="ETHUSDT",
    )

    with pytest.raises(AcquisitionError):
        c.certify_acquisition(cache, invalid)

    assert ledger_rows(cache) == []


def test_unsupported_evidence(cache):
    with pytest.raises(
        AcquisitionError,
        match="UNSUPPORTED_ACQUISITION_EVIDENCE",
    ):
        c.certify_acquisition(cache, {})

    assert ledger_rows(cache) == []


def test_cancel_before_certification(cache):
    result = acquire_rest(cache)

    with pytest.raises(AcquisitionCancelled):
        c.certify_acquisition(
            cache,
            result,
            cancelled=lambda: True,
        )

    assert not covered(cache, result)
    assert ledger_rows(cache) == []


def test_cancel_during_reconciliation(
    cache, monkeypatch
):
    result = acquire_rest(cache)

    original = reconcile.fingerprint_persisted

    def interrupted(*args, **kwargs):
        raise AcquisitionCancelled(
            "TEST_RECONCILIATION_CANCELLED"
        )

    monkeypatch.setattr(
        reconcile,
        "fingerprint_persisted",
        interrupted,
    )

    with pytest.raises(AcquisitionCancelled):
        c.certify_acquisition(cache, result)

    monkeypatch.setattr(
        reconcile,
        "fingerprint_persisted",
        original,
    )

    assert not covered(cache, result)
    assert ledger_rows(cache) == []


def test_cancel_after_ledger_insert(
    cache, monkeypatch
):
    result = acquire_rest(cache)

    original = coverage._connect

    from contextlib import contextmanager

    state = {"inserted": False}

    @contextmanager
    def observed_connection(cache_arg):
        with original(cache_arg) as conn:

            def trace(statement):
                if (
                    "INSERT INTO portable_verified_coverage"
                    in statement
                ):
                    state["inserted"] = True

            conn.set_trace_callback(trace)

            yield conn

    monkeypatch.setattr(
        coverage,
        "_connect",
        observed_connection,
    )

    with pytest.raises(AcquisitionCancelled):
        c.certify_acquisition(
            cache,
            result,
            cancelled=lambda: state["inserted"],
        )

    assert state["inserted"]
    assert not covered(cache, result)
    assert ledger_rows(cache) == []


def test_concurrent_writer_excluded(
    cache, monkeypatch
):
    result = acquire_rest(cache)

    original = reconcile.fingerprint_persisted

    state = {"writer_blocked": False}

    def verify_with_competing_writer(
        conn, *args, **kwargs
    ):
        assert conn.in_transaction

        with closing(
            sqlite3.connect(
                str(cache.path),
                timeout=0.05,
            )
        ) as writer:

            with pytest.raises(
                sqlite3.OperationalError,
                match="locked",
            ):
                writer.execute(
                    "UPDATE agg_trades SET price='999'"
                )

            writer.rollback()

        state["writer_blocked"] = True

        return original(
            conn, *args, **kwargs
        )

    monkeypatch.setattr(
        reconcile,
        "fingerprint_persisted",
        verify_with_competing_writer,
    )

    c.certify_acquisition(cache, result)

    assert state["writer_blocked"]
    assert covered(cache, result)


def test_mutation_after_certification(cache):
    result = acquire_rest(cache)

    c.certify_acquisition(cache, result)

    assert covered(cache, result)

    mutate(
        cache,
        "UPDATE agg_trades SET price='999'",
    )

    assert not covered(cache, result)
    assert ledger_rows(cache) == []


def test_failed_recertification_preserves_valid_record(
    cache
):
    result = acquire_rest(cache)

    c.certify_acquisition(cache, result)

    before = ledger_rows(cache)

    invalid = replace(
        result,
        fingerprint=replace(
            result.fingerprint,
            sha256="0" * 64,
        ),
    )

    with pytest.raises(AcquisitionError):
        c.certify_acquisition(cache, invalid)

    assert ledger_rows(cache) == before
    assert covered(cache, result)


def test_independent_installation(
    cache, tmp_path, monkeypatch
):
    import paths
    from plugins.backtest import service

    result = acquire_rest(cache)

    c.certify_acquisition(cache, result)

    other_root = tmp_path / "another-installation"
    other_root.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: other_root,
    )

    other_cache = service.open_aggtrade_cache()

    assert other_cache.path != cache.path

    assert not covered(other_cache, result)

    with pytest.raises(AcquisitionError):
        c.certify_acquisition(
            other_cache, result
        )

    assert ledger_rows(other_cache) == []


@pytest.mark.parametrize(
    "batch_size",
    [1, 2, 2000],
)
def test_certification_batch_independence(
    cache, batch_size
):
    result = acquire_rest(cache)

    certified = c.certify_acquisition(
        cache,
        result,
        batch_size=batch_size,
    )

    assert certified.fingerprint == result.fingerprint
    assert covered(cache, result)
