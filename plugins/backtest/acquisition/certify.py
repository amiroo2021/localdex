"""Transactional certification of historical acquisition evidence.

Only successful archive or strict REST acquisition results
are eligible for certification.

Persisted records are reconciled and coverage is written
inside the same SQLite write transaction.

No network requests or live trading operations occur here.
"""

from __future__ import annotations

import json
import re
import time

from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone

from . import coverage
from . import reconcile
from .archive import AcquisitionError, ArchiveResult
from .rest import RestResult


@dataclass(frozen=True)
class CertificationResult:
    market: str
    symbol: str
    start_ms: int
    end_ms: int
    source: str
    verification_version: int
    verified_at_ms: int
    fingerprint: reconcile.TradeFingerprint


def _require(condition, error):
    if not condition:
        raise AcquisitionError(error)


def _valid_integer(value):
    return (
        type(value) is int
        and 0 <= value <= reconcile.MAX_INT
    )


def _validate_common(result):
    market, symbol = coverage._identity(
        result.market,
        result.symbol,
    )

    start_ms, end_ms = coverage._interval(
        result.start_ms,
        result.end_ms,
    )

    fingerprint = result.fingerprint

    reconcile.assert_reconciled(
        fingerprint,
        fingerprint,
    )

    _require(
        _valid_integer(result.parsed_rows)
        and _valid_integer(result.inserted_rows)
        and result.inserted_rows <= result.parsed_rows
        and result.parsed_rows == fingerprint.count,
        "INVALID_ACQUISITION_COUNTS",
    )

    if fingerprint.count == 0:
        _require(
            fingerprint.first_id is None
            and fingerprint.last_id is None,
            "INVALID_EMPTY_FINGERPRINT",
        )
    else:
        _require(
            _valid_integer(fingerprint.first_id)
            and _valid_integer(fingerprint.last_id)
            and fingerprint.last_id >= fingerprint.first_id
            and (
                fingerprint.last_id
                - fingerprint.first_id + 1
            ) >= fingerprint.count,
            "INVALID_FINGERPRINT_ID_RANGE",
        )

    return market, symbol, start_ms, end_ms


def _validate_archive(result):
    _require(
        isinstance(result.day, str),
        "INVALID_ARCHIVE_DAY",
    )

    try:
        day = date.fromisoformat(result.day)
    except ValueError as exc:
        raise AcquisitionError(
            "INVALID_ARCHIVE_DAY"
        ) from exc

    _require(
        day.isoformat() == result.day
        and day < datetime.now(timezone.utc).date(),
        "INVALID_ARCHIVE_DAY",
    )

    expected_start = int(
        datetime(
            day.year,
            day.month,
            day.day,
            tzinfo=timezone.utc,
        ).timestamp() * 1000
    )

    _require(
        result.start_ms == expected_start
        and result.end_ms == expected_start + 86400000 - 1,
        "INVALID_ARCHIVE_INTERVAL",
    )

    _require(
        isinstance(result.sha256, str)
        and re.fullmatch(
            r"[0-9a-f]{64}",
            result.sha256,
        ) is not None,
        "INVALID_ARCHIVE_CHECKSUM",
    )

    _require(
        _valid_integer(result.compressed_bytes)
        and result.compressed_bytes > 0
        and result.fingerprint.count > 0,
        "INVALID_ARCHIVE_EVIDENCE",
    )


def _validate_rest(result):
    fingerprint = result.fingerprint

    _require(
        result.start_boundary_verified is True,
        "REST_START_BOUNDARY_UNVERIFIED",
    )

    _require(
        result.completion_reason == "END_BOUNDARY_OBSERVED",
        "REST_END_BOUNDARY_UNVERIFIED",
    )

    _require(
        result.end_ms - result.start_ms < 3600000,
        "INVALID_REST_INTERVAL",
    )

    _require(
        _valid_integer(result.pages)
        and result.pages > 0
        and _valid_integer(result.requests)
        and result.requests >= result.pages,
        "INVALID_REST_REQUEST_COUNTS",
    )

    _require(
        _valid_integer(result.boundary_trade_id)
        and _valid_integer(result.boundary_timestamp_ms)
        and result.boundary_timestamp_ms > result.end_ms,
        "INVALID_REST_END_BOUNDARY",
    )

    _require(
        result.first_trade_id == fingerprint.first_id
        and result.last_trade_id == fingerprint.last_id,
        "REST_FINGERPRINT_ID_MISMATCH",
    )

    if fingerprint.count:
        first_id = fingerprint.first_id
        last_id = fingerprint.last_id

        _require(
            last_id - first_id + 1 == fingerprint.count,
            "REST_FINGERPRINT_ID_GAP",
        )

        _require(
            result.boundary_trade_id == last_id + 1,
            "REST_END_BOUNDARY_ID_MISMATCH",
        )
    else:
        first_id = result.boundary_trade_id

    if first_id == 0:
        _require(
            result.preceding_trade_id is None
            and result.preceding_timestamp_ms is None,
            "INVALID_REST_START_BOUNDARY",
        )
    else:
        _require(
            _valid_integer(result.preceding_trade_id)
            and result.preceding_trade_id == first_id - 1
            and _valid_integer(result.preceding_timestamp_ms)
            and result.preceding_timestamp_ms < result.start_ms,
            "INVALID_REST_START_BOUNDARY",
        )


def _validate_evidence(result):
    if type(result) is ArchiveResult:
        source = "archive"
    elif type(result) is RestResult:
        source = "rest"
    else:
        raise AcquisitionError(
            "UNSUPPORTED_ACQUISITION_EVIDENCE"
        )

    identity = _validate_common(result)

    if source == "archive":
        _validate_archive(result)
    else:
        _validate_rest(result)

    return source, identity


def certify_acquisition(
    cache,
    result,
    *,
    batch_size=2000,
    cancelled=None,
):
    """Reconcile and certify one completed acquisition.

    SQLite BEGIN IMMEDIATE prevents concurrent database
    writers from changing records between reconciliation
    and certification.

    The orchestration layer must separately coordinate
    acquisition jobs through the installation-local lock.

    Acquisition results must originate from the trusted
    internal archive or REST ingestion implementation.
    """

    coverage._check_cancel(cancelled)

    source, identity = _validate_evidence(result)

    market, symbol, start_ms, end_ms = identity

    coverage.initialize_ledger(cache)

    coverage._check_cancel(cancelled)

    with coverage._connect(cache) as conn:
        conn.execute("BEGIN IMMEDIATE")

        coverage._check_cancel(cancelled)

        actual = reconcile.fingerprint_persisted(
            conn,
            market,
            symbol,
            start_ms,
            end_ms,
            batch_size=batch_size,
            cancelled=cancelled,
        )

        reconcile.assert_reconciled(
            result.fingerprint,
            actual,
        )

        coverage._check_cancel(cancelled)

        verified_at_ms = time.time_ns() // 1000000

        evidence = json.dumps(
            {
                "source": source,
                "acquisition": asdict(result),
                "reconciled_fingerprint": asdict(actual),
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )

        conn.execute(
            """
            INSERT INTO portable_verified_coverage (
                market,
                symbol,
                start_ms,
                end_ms,
                source,
                verification_version,
                verified_at_ms,
                evidence_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (
                market,
                symbol,
                start_ms,
                end_ms,
                source,
                verification_version
            ) DO UPDATE SET
                verified_at_ms=excluded.verified_at_ms,
                evidence_json=excluded.evidence_json
            """,
            (
                market,
                symbol,
                start_ms,
                end_ms,
                source,
                coverage.VERIFICATION_VERSION,
                verified_at_ms,
                evidence,
            ),
        )

        coverage._check_cancel(cancelled)

        certified = CertificationResult(
            market=market,
            symbol=symbol,
            start_ms=start_ms,
            end_ms=end_ms,
            source=source,
            verification_version=coverage.VERIFICATION_VERSION,
            verified_at_ms=verified_at_ms,
            fingerprint=actual,
        )

    return certified
