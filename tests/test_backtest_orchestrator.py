"""Offline qualification of historical acquisition orchestration."""

from dataclasses import replace
from datetime import datetime, timezone
from urllib.error import HTTPError

import pytest

from plugins.backtest.acquisition import orchestrator as o
from plugins.backtest.acquisition import coverage
from plugins.backtest.acquisition import certify

from plugins.backtest.acquisition.archive import (
    AcquisitionError,
    AcquisitionCancelled,
)

from test_backtest_certify import (
    cache,
    acquire_archive,
    acquire_rest,
)

import test_backtest_rest as rest_tests


def ensure(cache, result, **kwargs):
    return o.ensure_verified_coverage(
        cache,
        result.market,
        result.symbol,
        result.start_ms,
        result.end_ms,
        **kwargs,
    )


def deny_network(*args, **kwargs):
    pytest.fail("Unexpected HTTP request")


def covered(cache, result):
    return coverage.coverage_covers(
        cache,
        result.market,
        result.symbol,
        result.start_ms,
        result.end_ms,
    )


def test_verified_cache_hit(cache):
    evidence = acquire_archive(cache)

    certify.certify_acquisition(cache, evidence)

    result = ensure(
        cache,
        evidence,
        archive_opener=deny_network,
        rest_opener=deny_network,
    )

    assert result.status == "COMPLETE"
    assert result.cache_hit
    assert result.requests == 0
    assert result.acquisition_units == 0
    assert result.archive_days == 0
    assert result.rest_intervals == 0


def test_archive_acquisition(cache, monkeypatch):
    evidence = acquire_archive(cache)

    assert not covered(cache, evidence)

    calls = []

    def ingest(
        cache_arg, market, symbol, day, **kwargs
    ):
        calls.append((market, symbol, day))
        return evidence

    monkeypatch.setattr(
        o.archive, "ingest_archive_day", ingest
    )

    result = ensure(cache, evidence)

    assert result.status == "COMPLETE"
    assert not result.cache_hit
    assert result.archive_days == 1
    assert result.rest_intervals == 0
    assert result.acquisition_units == 1
    assert result.archive_bytes == evidence.compressed_bytes
    assert result.parsed_rows == evidence.parsed_rows
    assert covered(cache, evidence)

    assert calls == [
        (
            evidence.market,
            evidence.symbol,
            evidence.day,
        )
    ]


def test_partial_day_uses_full_archive(
    cache, monkeypatch
):
    evidence = acquire_archive(cache)

    monkeypatch.setattr(
        o.archive,
        "ingest_archive_day",
        lambda *args, **kwargs: evidence,
    )

    result = o.ensure_verified_coverage(
        cache,
        evidence.market,
        evidence.symbol,
        evidence.start_ms + 1000,
        evidence.start_ms + 2000,
    )

    assert result.archive_days == 1
    assert covered(cache, evidence)


def test_archive_integrity_failure_no_fallback(
    cache, monkeypatch
):
    evidence = acquire_archive(cache)

    def fail(*args, **kwargs):
        raise AcquisitionError(
            "ARCHIVE_CHECKSUM_MISMATCH"
        )

    monkeypatch.setattr(
        o.archive, "ingest_archive_day", fail
    )

    monkeypatch.setattr(
        o.rest,
        "ingest_rest_range",
        deny_network,
    )

    with pytest.raises(
        AcquisitionError,
        match="ARCHIVE_CHECKSUM_MISMATCH",
    ):
        ensure(cache, evidence)

    assert not covered(cache, evidence)


def test_archive_404_rest_fallback(
    cache, monkeypatch
):
    evidence = acquire_rest(cache)

    # Spot fallback avoids the futures history limit.
    assert evidence.market == "spot"

    calls = []

    def missing_archive(*args, **kwargs):
        calls.append("archive")

        kwargs["opener"](
            o.urllib.request.Request(
                "https://data.binance.vision/test"
            ),
            timeout=1,
        )

    def missing_http(request, timeout):
        raise HTTPError(
            request.full_url,
            404,
            "Not Found",
            {},
            None,
        )

    def ingest_rest(
        cache_arg, market, symbol,
        start_ms, end_ms, **kwargs
    ):
        calls.append("rest")

        assert start_ms == evidence.start_ms
        assert end_ms == evidence.end_ms
        assert kwargs["limits"].verify_start_boundary

        return evidence

    monkeypatch.setattr(
        o.archive,
        "ingest_archive_day",
        missing_archive,
    )

    monkeypatch.setattr(
        o.rest,
        "ingest_rest_range",
        ingest_rest,
    )

    result = ensure(
        cache,
        evidence,
        archive_opener=missing_http,
    )

    assert calls == ["archive", "rest"]
    assert result.requests == 1
    assert result.acquisition_units == 2
    assert result.rest_intervals == 1
    assert result.archive_days == 0
    assert covered(cache, evidence)


@pytest.mark.parametrize(
    "status", [403, 418, 429, 500, 503]
)
def test_non404_does_not_fallback(
    cache, monkeypatch, status
):
    evidence = acquire_archive(cache)

    def ingest(*args, **kwargs):
        kwargs["opener"](
            o.urllib.request.Request(
                "https://data.binance.vision/test"
            ),
            timeout=1,
        )

    def fail(request, timeout):
        raise HTTPError(
            request.full_url,
            status,
            "Test HTTP failure",
            {},
            None,
        )

    monkeypatch.setattr(
        o.archive, "ingest_archive_day", ingest
    )

    monkeypatch.setattr(
        o.rest,
        "ingest_rest_range",
        deny_network,
    )

    with pytest.raises(HTTPError) as error:
        ensure(
            cache,
            evidence,
            archive_opener=fail,
        )

    assert error.value.code == status
    assert not covered(cache, evidence)


def test_cancel_before_acquisition(cache):
    evidence = acquire_archive(cache)

    with pytest.raises(AcquisitionCancelled):
        ensure(
            cache,
            evidence,
            cancelled=lambda: True,
            archive_opener=deny_network,
        )

    assert not covered(cache, evidence)


def test_cancel_before_certification(
    cache, monkeypatch
):
    evidence = acquire_archive(cache)

    state = {"cancelled": False}

    def ingest(*args, **kwargs):
        state["cancelled"] = True
        return evidence

    monkeypatch.setattr(
        o.archive, "ingest_archive_day", ingest
    )

    with pytest.raises(AcquisitionCancelled):
        ensure(
            cache,
            evidence,
            cancelled=lambda: state["cancelled"],
        )

    assert not covered(cache, evidence)


def test_resume_after_cancel(
    cache, monkeypatch
):
    evidence = acquire_archive(cache)

    monkeypatch.setattr(
        o.archive,
        "ingest_archive_day",
        lambda *args, **kwargs: evidence,
    )

    def progress(event):
        if event["stage"] == "interval_certified":
            raise AcquisitionCancelled(
                "TEST_INTERRUPTION"
            )

    with pytest.raises(AcquisitionCancelled):
        ensure(
            cache,
            evidence,
            on_progress=progress,
        )

    assert covered(cache, evidence)

    result = ensure(
        cache,
        evidence,
        archive_opener=deny_network,
        rest_opener=deny_network,
    )

    assert result.cache_hit
    assert result.requests == 0


def test_acquisition_lock_busy(cache):
    evidence = acquire_archive(cache)

    with coverage.acquisition_lock():
        with pytest.raises(
            coverage.AcquisitionBusy
        ):
            ensure(
                cache,
                evidence,
                archive_opener=deny_network,
            )

    assert not covered(cache, evidence)


def test_request_budget(cache, monkeypatch):
    evidence = acquire_archive(cache)

    def fake_open(request, timeout):
        return object()

    def ingest(*args, **kwargs):
        request = o.urllib.request.Request(
            "https://data.binance.vision/test"
        )

        kwargs["opener"](request, timeout=1)
        kwargs["opener"](request, timeout=1)

        pytest.fail("Request budget was bypassed")

    monkeypatch.setattr(
        o.archive, "ingest_archive_day", ingest
    )

    with pytest.raises(
        AcquisitionError,
        match="JOB_REQUEST_BUDGET_EXHAUSTED",
    ):
        ensure(
            cache,
            evidence,
            limits=o.AcquisitionLimits(
                max_requests=1
            ),
            archive_opener=fake_open,
        )

    assert not covered(cache, evidence)


def test_archive_byte_budget_forwarded(
    cache, monkeypatch
):
    evidence = acquire_archive(cache)

    def ingest(*args, **kwargs):
        assert kwargs["limits"].max_zip_bytes == 1024

        raise AcquisitionError(
            "COMPRESSED_ARCHIVE_LIMIT"
        )

    monkeypatch.setattr(
        o.archive, "ingest_archive_day", ingest
    )

    with pytest.raises(
        AcquisitionError,
        match="COMPRESSED_ARCHIVE_LIMIT",
    ):
        ensure(
            cache,
            evidence,
            limits=o.AcquisitionLimits(
                max_archive_bytes=1024
            ),
        )

    assert not covered(cache, evidence)


def test_unit_budget_preserves_certification(
    cache, monkeypatch
):
    evidence = acquire_archive(cache)

    monkeypatch.setattr(
        o.archive,
        "ingest_archive_day",
        lambda *args, **kwargs: evidence,
    )

    with pytest.raises(
        AcquisitionError,
        match="JOB_UNIT_BUDGET_EXHAUSTED",
    ):
        o.ensure_verified_coverage(
            cache,
            evidence.market,
            evidence.symbol,
            evidence.start_ms,
            evidence.end_ms + 1,
            limits=o.AcquisitionLimits(
                max_units=1
            ),
        )

    assert covered(cache, evidence)


def test_no_progress_detection(
    cache, monkeypatch
):
    evidence = acquire_archive(cache)

    monkeypatch.setattr(
        o.archive,
        "ingest_archive_day",
        lambda *args, **kwargs: evidence,
    )

    monkeypatch.setattr(
        o.coverage,
        "missing_ranges",
        lambda *args, **kwargs: [
            (
                evidence.start_ms,
                evidence.end_ms,
            )
        ],
    )

    with pytest.raises(
        AcquisitionError,
        match="ACQUISITION_NO_PROGRESS",
    ):
        ensure(cache, evidence)


def test_final_coverage_rechecked(
    cache, monkeypatch
):
    evidence = acquire_archive(cache)

    monkeypatch.setattr(
        o.archive,
        "ingest_archive_day",
        lambda *args, **kwargs: evidence,
    )

    monkeypatch.setattr(
        o.coverage,
        "coverage_covers",
        lambda *args, **kwargs: False,
    )

    with pytest.raises(
        AcquisitionError,
        match="FINAL_COVERAGE_INCOMPLETE",
    ):
        ensure(cache, evidence)


def test_progress_events(cache, monkeypatch):
    evidence = acquire_archive(cache)

    monkeypatch.setattr(
        o.archive,
        "ingest_archive_day",
        lambda *args, **kwargs: evidence,
    )

    events = []

    ensure(
        cache,
        evidence,
        on_progress=events.append,
    )

    assert [event["stage"] for event in events] == [
        "acquisition_started",
        "archive_started",
        "certification_started",
        "interval_certified",
        "acquisition_complete",
    ]


def test_range_budget(cache):
    evidence = acquire_archive(cache)

    with pytest.raises(
        AcquisitionError,
        match="JOB_RANGE_LIMIT",
    ):
        o.ensure_verified_coverage(
            cache,
            evidence.market,
            evidence.symbol,
            evidence.start_ms,
            evidence.end_ms + 1,
            limits=o.AcquisitionLimits(
                max_range_days=1
            ),
        )


def test_future_range_rejected(cache):
    now = o.time.time_ns() // 1_000_000

    with pytest.raises(
        AcquisitionError,
        match="FUTURE_ACQUISITION_RANGE",
    ):
        o.ensure_verified_coverage(
            cache,
            "spot",
            "BTCUSDT",
            now + 10000,
            now + 20000,
        )


def test_deadline(cache, monkeypatch):
    evidence = acquire_archive(cache)

    clock = {"value": 0.0}

    monkeypatch.setattr(
        o.time,
        "monotonic",
        lambda: clock["value"],
    )

    def ingest(*args, **kwargs):
        clock["value"] = 100.0
        return evidence

    monkeypatch.setattr(
        o.archive, "ingest_archive_day", ingest
    )

    with pytest.raises(
        AcquisitionError,
        match="ACQUISITION_JOB_DEADLINE",
    ):
        ensure(
            cache,
            evidence,
            limits=o.AcquisitionLimits(
                max_seconds=10
            ),
        )

    assert not covered(cache, evidence)


def test_independent_installation(
    cache, monkeypatch, tmp_path
):
    import paths
    from plugins.backtest import service

    evidence = acquire_archive(cache)

    certify.certify_acquisition(cache, evidence)

    root = tmp_path / "other-portable-instance"
    root.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: root,
    )

    other_cache = service.open_aggtrade_cache()

    assert other_cache.path != cache.path
    assert not covered(other_cache, evidence)


@pytest.mark.parametrize(
    "changes",
    [
        {"max_units": 0},
        {"max_requests": 0},
        {"max_archive_bytes": 0},
        {"max_range_days": 0},
        {"max_seconds": 0},
        {"max_seconds": float("inf")},
        {"lock_timeout": -1},
        {"certification_batch_size": 10001},
    ],
)
def test_invalid_limits(changes):
    with pytest.raises(ValueError):
        o.AcquisitionLimits(**changes)


def test_non_strict_rest_rejected():
    with pytest.raises(
        ValueError,
        match="STRICT_REST_REQUIRED",
    ):
        o.AcquisitionLimits(
            rest_limits=replace(
                o.rest.RestLimits(),
                verify_start_boundary=False,
            )
        )


def test_utc_day_conversion():
    value = int(
        datetime(
            2025, 1, 1,
            tzinfo=timezone.utc,
        ).timestamp() * 1000
    )

    assert o._utc_day(value) == "2025-01-01"
    assert o._utc_day(value - 1) == "2024-12-31"
    assert o._utc_day(value + o.DAY_MS) == "2025-01-02"


def test_cache_hit_invalidated_by_callback(cache):
    import sqlite3
    from contextlib import closing

    evidence = acquire_archive(cache)

    certify.certify_acquisition(cache, evidence)

    assert covered(cache, evidence)

    def progress(event):
        if event["stage"] == "verified_cache_hit":
            with closing(
                sqlite3.connect(str(cache.path))
            ) as conn:
                with conn:
                    conn.execute(
                        "UPDATE agg_trades "
                        "SET price='999'"
                    )

    with pytest.raises(
        AcquisitionError,
        match="FINAL_COVERAGE_INCOMPLETE",
    ):
        ensure(
            cache,
            evidence,
            on_progress=progress,
            archive_opener=deny_network,
            rest_opener=deny_network,
        )

    assert not covered(cache, evidence)


def test_multiple_utc_days_routing(
    cache, monkeypatch
):
    evidence = acquire_archive(cache)

    start = evidence.start_ms
    end = evidence.end_ms + o.DAY_MS

    pending = [
        (start, end),
    ]

    days = []

    def ingest(
        cache_arg, market, symbol, day, **kwargs
    ):
        offset = len(days) * o.DAY_MS

        days.append(day)

        return replace(
            evidence,
            day=day,
            start_ms=evidence.start_ms + offset,
            end_ms=evidence.end_ms + offset,
        )

    def certify_interval(cache_arg, result, **kwargs):
        if result.end_ms < end:
            pending[:] = [
                (result.end_ms + 1, end)
            ]
        else:
            pending.clear()

        from types import SimpleNamespace

        return SimpleNamespace(
            source="archive",
            start_ms=result.start_ms,
            end_ms=result.end_ms,
        )

    monkeypatch.setattr(
        o.archive, "ingest_archive_day", ingest
    )

    monkeypatch.setattr(
        o.certify,
        "certify_acquisition",
        certify_interval,
    )

    monkeypatch.setattr(
        o.coverage,
        "missing_ranges",
        lambda *args: list(pending),
    )

    monkeypatch.setattr(
        o.coverage,
        "coverage_covers",
        lambda *args: not pending,
    )

    result = o.ensure_verified_coverage(
        cache,
        evidence.market,
        evidence.symbol,
        start,
        end,
        archive_opener=deny_network,
        rest_opener=deny_network,
    )

    assert days == [
        o._utc_day(start),
        o._utc_day(start + o.DAY_MS),
    ]

    assert result.archive_days == 2
    assert result.acquisition_units == 2
    assert result.status == "COMPLETE"


def test_rest_hourly_segmentation(
    cache, monkeypatch
):
    evidence = acquire_rest(cache)

    start = evidence.start_ms

    end = start + 2 * o.HOUR_MS + 99

    pending = [(start, end)]
    intervals = []
    archive_attempts = []

    def missing_archive(*args, **kwargs):
        archive_attempts.append(args[3])

        raise o.ArchiveUnavailable(
            "ARCHIVE_HTTP_404"
        )

    def ingest(
        cache_arg, market, symbol,
        left, right, **kwargs
    ):
        assert right - left + 1 <= o.HOUR_MS
        assert kwargs["limits"].verify_start_boundary

        intervals.append((left, right))

        return replace(
            evidence,
            start_ms=left,
            end_ms=right,
        )

    def certify_interval(cache_arg, result, **kwargs):
        if result.end_ms < end:
            pending[:] = [
                (result.end_ms + 1, end)
            ]
        else:
            pending.clear()

        from types import SimpleNamespace

        return SimpleNamespace(
            source="rest",
            start_ms=result.start_ms,
            end_ms=result.end_ms,
        )

    monkeypatch.setattr(
        o.archive,
        "ingest_archive_day",
        missing_archive,
    )

    monkeypatch.setattr(
        o.rest,
        "ingest_rest_range",
        ingest,
    )

    monkeypatch.setattr(
        o.certify,
        "certify_acquisition",
        certify_interval,
    )

    monkeypatch.setattr(
        o.coverage,
        "missing_ranges",
        lambda *args: list(pending),
    )

    monkeypatch.setattr(
        o.coverage,
        "coverage_covers",
        lambda *args: not pending,
    )

    result = o.ensure_verified_coverage(
        cache,
        "spot",
        evidence.symbol,
        start,
        end,
        archive_opener=deny_network,
        rest_opener=deny_network,
    )

    assert intervals == [
        (
            start,
            start + o.HOUR_MS - 1,
        ),
        (
            start + o.HOUR_MS,
            start + 2 * o.HOUR_MS - 1,
        ),
        (
            start + 2 * o.HOUR_MS,
            end,
        ),
    ]

    assert len(archive_attempts) == 1
    assert result.rest_intervals == 3
    assert result.acquisition_units == 4


def test_completion_callback_invalidates_coverage(
    cache, monkeypatch
):
    import sqlite3
    from contextlib import closing

    evidence = acquire_archive(cache)

    monkeypatch.setattr(
        o.archive,
        "ingest_archive_day",
        lambda *args, **kwargs: evidence,
    )

    def progress(event):
        if event["stage"] == "acquisition_complete":
            with closing(
                sqlite3.connect(str(cache.path))
            ) as conn:
                with conn:
                    conn.execute(
                        "DELETE FROM agg_trades"
                    )

    with pytest.raises(
        AcquisitionError,
        match="FINAL_COVERAGE_INCOMPLETE",
    ):
        ensure(
            cache,
            evidence,
            on_progress=progress,
        )

    assert not covered(cache, evidence)


def test_archive_budget_across_units(
    cache, monkeypatch
):
    evidence = acquire_archive(cache)

    calls = []

    def ingest(*args, **kwargs):
        calls.append(
            kwargs["limits"].max_zip_bytes
        )

        if len(calls) > 1:
            raise AcquisitionError(
                "UNEXPECTED_SECOND_DOWNLOAD"
            )

        return evidence

    monkeypatch.setattr(
        o.archive,
        "ingest_archive_day",
        ingest,
    )

    with pytest.raises(
        AcquisitionError,
        match="JOB_ARCHIVE_BYTE_BUDGET",
    ):
        o.ensure_verified_coverage(
            cache,
            evidence.market,
            evidence.symbol,
            evidence.start_ms,
            evidence.end_ms + 1,
            limits=o.AcquisitionLimits(
                max_archive_bytes=(
                    evidence.compressed_bytes
                ),
            ),
        )

    assert calls == [
        evidence.compressed_bytes
    ]

    assert covered(cache, evidence)


def test_old_futures_archive_unavailable(
    cache, monkeypatch
):
    evidence = acquire_archive(cache)

    def missing(*args, **kwargs):
        raise o.ArchiveUnavailable(
            "ARCHIVE_HTTP_404"
        )

    monkeypatch.setattr(
        o.archive,
        "ingest_archive_day",
        missing,
    )

    monkeypatch.setattr(
        o.rest,
        "ingest_rest_range",
        deny_network,
    )

    with pytest.raises(
        AcquisitionError,
        match="NO_ELIGIBLE_HISTORICAL_SOURCE",
    ):
        o.ensure_verified_coverage(
            cache,
            "futures",
            evidence.symbol,
            evidence.start_ms,
            evidence.end_ms,
        )


def test_rest_deadline_budget_forwarded(
    cache, monkeypatch
):
    evidence = acquire_rest(cache)

    def missing(*args, **kwargs):
        raise o.ArchiveUnavailable(
            "ARCHIVE_HTTP_404"
        )

    def ingest(*args, **kwargs):
        limits = kwargs["limits"]

        assert 0 < limits.max_seconds <= 30
        assert limits.max_requests <= 5
        assert limits.verify_start_boundary

        return evidence

    monkeypatch.setattr(
        o.archive,
        "ingest_archive_day",
        missing,
    )

    monkeypatch.setattr(
        o.rest,
        "ingest_rest_range",
        ingest,
    )

    result = ensure(
        cache,
        evidence,
        limits=o.AcquisitionLimits(
            max_seconds=30,
            max_requests=5,
        ),
    )

    assert result.status == "COMPLETE"
    assert result.rest_intervals == 1
    assert covered(cache, evidence)
