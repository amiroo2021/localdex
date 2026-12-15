"""Portable, bounded historical acquisition orchestration.

Coordinates archive and strict REST acquisition using
installation-local locking and verified coverage.

No live trading dependencies or frontend dependencies.
"""

from __future__ import annotations

import math
import time
import urllib.error
import urllib.request

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone, timedelta

from . import archive, rest, coverage, certify
from .archive import AcquisitionError, AcquisitionCancelled


DAY_MS = 86_400_000
HOUR_MS = 3_600_000
TWO_DAYS_MS = 2 * DAY_MS

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class ArchiveUnavailable(AcquisitionError):
    """The expected archive or checksum returned HTTP 404."""


@dataclass(frozen=True)
class AcquisitionLimits:
    max_seconds: float = 3600.0
    max_units: int = 128
    max_requests: int = 6000
    max_archive_bytes: int = 2 << 30
    max_range_days: int = 366
    lock_timeout: float = 0.0
    certification_batch_size: int = 2000

    archive_limits: archive.ArchiveLimits = field(
        default_factory=archive.ArchiveLimits
    )

    rest_limits: rest.RestLimits = field(
        default_factory=rest.RestLimits
    )

    def __post_init__(self):
        for name in (
            "max_units",
            "max_requests",
            "max_archive_bytes",
            "max_range_days",
            "certification_batch_size",
        ):
            value = getattr(self, name)

            if type(value) is not int or value <= 0:
                raise ValueError(f"INVALID_LIMIT:{name}")

        if self.certification_batch_size > 10000:
            raise ValueError("CERTIFICATION_BATCH_LIMIT")

        if (
            not math.isfinite(self.max_seconds)
            or self.max_seconds <= 0
        ):
            raise ValueError("INVALID_JOB_DEADLINE")

        if (
            not math.isfinite(self.lock_timeout)
            or self.lock_timeout < 0
        ):
            raise ValueError("INVALID_LOCK_TIMEOUT")

        if not isinstance(
            self.archive_limits, archive.ArchiveLimits
        ):
            raise ValueError("INVALID_ARCHIVE_LIMITS")

        if not isinstance(
            self.rest_limits, rest.RestLimits
        ):
            raise ValueError("INVALID_REST_LIMITS")

        if not self.rest_limits.verify_start_boundary:
            raise ValueError("STRICT_REST_REQUIRED")


@dataclass(frozen=True)
class AcquisitionResult:
    market: str
    symbol: str
    start_ms: int
    end_ms: int
    status: str
    cache_hit: bool
    archive_days: int
    rest_intervals: int
    acquisition_units: int
    requests: int
    archive_bytes: int
    parsed_rows: int
    inserted_rows: int
    elapsed_seconds: float


def _utc_day(timestamp_ms):
    return (
        EPOCH + timedelta(
            days=timestamp_ms // DAY_MS
        )
    ).date().isoformat()


def ensure_verified_coverage(
    cache,
    market,
    symbol,
    start_ms,
    end_ms,
    *,
    limits=None,
    cancelled=None,
    on_progress=None,
    archive_opener=None,
    rest_opener=None,
):
    """Acquire and certify all missing inclusive milliseconds.

    A successful return means the verified ledger covered
    the requested interval at the final coverage check.

    Failures and cancellation propagate to the caller.
    Previously committed certifications remain reusable.
    """

    limits = limits or AcquisitionLimits()

    market, symbol = coverage._identity(
        market, symbol
    )

    start_ms, end_ms = coverage._interval(
        start_ms, end_ms
    )

    if (
        end_ms - start_ms + 1
        > limits.max_range_days * DAY_MS
    ):
        raise AcquisitionError("JOB_RANGE_LIMIT")

    started = time.monotonic()
    deadline = started + limits.max_seconds

    now_ms = time.time_ns() // 1_000_000

    if end_ms >= now_ms:
        raise AcquisitionError("FUTURE_ACQUISITION_RANGE")

    archive_opener = (
        archive_opener or urllib.request.urlopen
    )

    rest_opener = (
        rest_opener or urllib.request.urlopen
    )

    units = 0
    requests = 0
    archive_bytes = 0
    archive_days = 0
    rest_intervals = 0
    parsed_rows = 0
    inserted_rows = 0

    unavailable_days = set()

    def checkpoint():
        if cancelled is not None and cancelled():
            raise AcquisitionCancelled(
                "ACQUISITION_JOB_CANCELLED"
            )

        if time.monotonic() >= deadline:
            raise AcquisitionError(
                "ACQUISITION_JOB_DEADLINE"
            )

        return False

    def remaining_seconds():
        checkpoint()
        return max(
            0.001,
            deadline - time.monotonic(),
        )

    def emit(stage, **details):
        checkpoint()

        if on_progress is not None:
            on_progress({
                "stage": stage,
                "market": market,
                "symbol": symbol,
                "units": units,
                "requests": requests,
                "archive_days": archive_days,
                "rest_intervals": rest_intervals,
                **details,
            })

        checkpoint()

    def forward_progress(event):
        checkpoint()

        if on_progress is not None:
            on_progress({
                **event,
                "market": market,
                "symbol": symbol,
                "job_units": units,
                "job_requests": requests,
            })

        checkpoint()

    def begin_unit():
        nonlocal units

        checkpoint()

        if units >= limits.max_units:
            raise AcquisitionError(
                "JOB_UNIT_BUDGET_EXHAUSTED"
            )

        units += 1

    def bounded_open(
        opener, request, timeout, *, is_archive
    ):
        nonlocal requests

        checkpoint()

        if requests >= limits.max_requests:
            raise AcquisitionError(
                "JOB_REQUEST_BUDGET_EXHAUSTED"
            )

        requests += 1

        try:
            return opener(
                request,
                timeout=min(
                    timeout,
                    remaining_seconds(),
                ),
            )

        except urllib.error.HTTPError as exc:
            if is_archive and exc.code == 404:
                exc.close()

                raise ArchiveUnavailable(
                    "ARCHIVE_HTTP_404"
                ) from exc

            raise

    def open_archive(request, timeout):
        return bounded_open(
            archive_opener,
            request,
            timeout,
            is_archive=True,
        )

    def open_rest(request, timeout):
        return bounded_open(
            rest_opener,
            request,
            timeout,
            is_archive=False,
        )

    def finish(cache_hit):
        checkpoint()

        return AcquisitionResult(
            market=market,
            symbol=symbol,
            start_ms=start_ms,
            end_ms=end_ms,
            status="COMPLETE",
            cache_hit=cache_hit,
            archive_days=archive_days,
            rest_intervals=rest_intervals,
            acquisition_units=units,
            requests=requests,
            archive_bytes=archive_bytes,
            parsed_rows=parsed_rows,
            inserted_rows=inserted_rows,
            elapsed_seconds=(
                time.monotonic() - started
            ),
        )

    checkpoint()

    rest._validate_cache_path(cache)

    with coverage.acquisition_lock(
        timeout=min(
            limits.lock_timeout,
            remaining_seconds(),
        ),
        cancelled=checkpoint,
    ):
        coverage.initialize_ledger(cache)

        gaps = coverage.missing_ranges(
            cache,
            market,
            symbol,
            start_ms,
            end_ms,
        )

        if not gaps:
            emit("verified_cache_hit")

            if not coverage.coverage_covers(
                cache,
                market,
                symbol,
                start_ms,
                end_ms,
            ):
                raise AcquisitionError(
                    "FINAL_COVERAGE_INCOMPLETE"
                )

            return finish(True)

        emit(
            "acquisition_started",
            missing_ranges=len(gaps),
        )

        while gaps:
            checkpoint()

            left, right = gaps[0]

            day_start = (
                left // DAY_MS
            ) * DAY_MS

            day_end = day_start + DAY_MS - 1
            day = _utc_day(left)

            today_start = (
                time.time_ns() // 1_000_000
                // DAY_MS
            ) * DAY_MS

            use_archive = (
                day_end < today_start
                and day not in unavailable_days
            )

            result = None

            if use_archive:
                remaining_bytes = (
                    limits.max_archive_bytes
                    - archive_bytes
                )

                if remaining_bytes <= 0:
                    raise AcquisitionError(
                        "JOB_ARCHIVE_BYTE_BUDGET"
                    )

                begin_unit()

                archive_limits = replace(
                    limits.archive_limits,
                    max_seconds=min(
                        limits.archive_limits.max_seconds,
                        remaining_seconds(),
                    ),
                    max_zip_bytes=min(
                        limits.archive_limits.max_zip_bytes,
                        remaining_bytes,
                    ),
                )

                emit(
                    "archive_started",
                    day=day,
                )

                try:
                    result = archive.ingest_archive_day(
                        cache,
                        market,
                        symbol,
                        day,
                        limits=archive_limits,
                        cancelled=checkpoint,
                        on_progress=forward_progress,
                        opener=open_archive,
                    )

                except ArchiveUnavailable:
                    unavailable_days.add(day)

                    emit(
                        "archive_unavailable",
                        day=day,
                    )

                if result is not None:
                    archive_bytes += (
                        result.compressed_bytes
                    )

            if result is None:
                current_ms = (
                    time.time_ns() // 1_000_000
                )

                if (
                    market == "futures"
                    and left < current_ms - TWO_DAYS_MS
                ):
                    raise AcquisitionError(
                        "NO_ELIGIBLE_HISTORICAL_SOURCE"
                    )

                rest_end = min(
                    right,
                    day_end,
                    left + HOUR_MS - 1,
                )

                if (
                    rest_end
                    > current_ms
                    - limits.rest_limits.settlement_delay_ms
                ):
                    raise AcquisitionError(
                        "UNSETTLED_REST_INTERVAL"
                    )

                remaining_requests = (
                    limits.max_requests - requests
                )

                if remaining_requests <= 0:
                    raise AcquisitionError(
                        "JOB_REQUEST_BUDGET_EXHAUSTED"
                    )

                begin_unit()

                rest_limits = replace(
                    limits.rest_limits,
                    max_seconds=min(
                        limits.rest_limits.max_seconds,
                        remaining_seconds(),
                    ),
                    max_requests=min(
                        limits.rest_limits.max_requests,
                        remaining_requests,
                    ),
                    verify_start_boundary=True,
                )

                emit(
                    "rest_started",
                    interval_start_ms=left,
                    interval_end_ms=rest_end,
                )

                result = rest.ingest_rest_range(
                    cache,
                    market,
                    symbol,
                    left,
                    rest_end,
                    limits=rest_limits,
                    cancelled=checkpoint,
                    on_progress=forward_progress,
                    opener=open_rest,
                )

            checkpoint()

            emit(
                "certification_started",
                interval_start_ms=result.start_ms,
                interval_end_ms=result.end_ms,
            )

            certified = certify.certify_acquisition(
                cache,
                result,
                batch_size=(
                    limits.certification_batch_size
                ),
                cancelled=checkpoint,
            )

            parsed_rows += result.parsed_rows
            inserted_rows += result.inserted_rows

            if certified.source == "archive":
                archive_days += 1
            elif certified.source == "rest":
                rest_intervals += 1
            else:
                raise AcquisitionError(
                    "UNKNOWN_CERTIFICATION_SOURCE"
                )

            new_gaps = coverage.missing_ranges(
                cache,
                market,
                symbol,
                start_ms,
                end_ms,
            )

            old_missing = sum(
                b - a + 1 for a, b in gaps
            )

            new_missing = sum(
                b - a + 1 for a, b in new_gaps
            )

            if new_missing >= old_missing:
                raise AcquisitionError(
                    "ACQUISITION_NO_PROGRESS"
                )

            gaps = new_gaps

            emit(
                "interval_certified",
                source=certified.source,
                interval_start_ms=certified.start_ms,
                interval_end_ms=certified.end_ms,
                remaining_ranges=len(gaps),
                remaining_ms=new_missing,
            )

        emit("acquisition_complete")

        if not coverage.coverage_covers(
            cache,
            market,
            symbol,
            start_ms,
            end_ms,
        ):
            raise AcquisitionError(
                "FINAL_COVERAGE_INCOMPLETE"
            )

        return finish(False)
