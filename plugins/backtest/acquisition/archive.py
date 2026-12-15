"""Bounded Binance historical aggregate-trade archive ingestion.

This module never submits orders or records coverage.
Coverage must be established by the acquisition orchestrator.
"""

from __future__ import annotations

import hashlib
import math
import re
import shutil
import sqlite3
import struct
import tempfile
import time
import urllib.request
import zipfile

from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

import paths


class AcquisitionError(RuntimeError):
    """Historical acquisition failed."""


class AcquisitionCancelled(AcquisitionError):
    """Historical acquisition was cancelled."""


@dataclass(frozen=True)
class ArchiveLimits:
    buffer_bytes: int = 64 * 1024
    batch_size: int = 2000
    min_free_bytes: int = 1 << 30
    max_zip_bytes: int = 512 << 20
    max_csv_bytes: int = 4 << 30
    max_line_bytes: int = 4096
    timeout: float = 30.0
    max_seconds: float = 1800.0

    def __post_init__(self):
        for name in (
            "buffer_bytes",
            "batch_size",
            "max_zip_bytes",
            "max_csv_bytes",
            "max_line_bytes",
        ):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"INVALID_LIMIT:{name}")

        if (
            type(self.min_free_bytes) is not int
            or self.min_free_bytes < 0
        ):
            raise ValueError("INVALID_DISK_RESERVE")

        for name in ("timeout", "max_seconds"):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"INVALID_LIMIT:{name}")


@dataclass(frozen=True)
class ArchiveResult:
    market: str
    symbol: str
    day: str
    start_ms: int
    end_ms: int
    sha256: str
    compressed_bytes: int
    parsed_rows: int
    inserted_rows: int
    fingerprint: "TradeFingerprint"


def _identity(market: str, symbol: str, day: str):
    if market not in {"spot", "futures"}:
        raise ValueError("INVALID_MARKET")

    symbol = symbol.strip().upper().replace("/", "")

    if not re.fullmatch(r"[A-Z0-9]{1,40}", symbol):
        raise ValueError("INVALID_SYMBOL")

    parsed = date.fromisoformat(day)

    if parsed.isoformat() != day:
        raise ValueError("INVALID_ARCHIVE_DATE")

    if parsed >= datetime.now(timezone.utc).date():
        raise ValueError("ARCHIVE_DAY_NOT_COMPLETE")

    start = int(
        datetime(
            parsed.year,
            parsed.month,
            parsed.day,
            tzinfo=timezone.utc,
        ).timestamp()
    ) * 1000

    return market, symbol, start, start + 86400000 - 1


def archive_url(market: str, symbol: str, day: str) -> str:
    market, symbol, _, _ = _identity(
        market, symbol, day
    )

    prefix = (
        "spot" if market == "spot" else "futures/um"
    )

    return (
        "https://data.binance.vision/data/"
        f"{prefix}/daily/aggTrades/{symbol}/"
        f"{symbol}-aggTrades-{day}.zip"
    )


def _check_disk(
    directory: Path,
    limits: ArchiveLimits,
    extra: int = 0,
):
    free = shutil.disk_usage(directory).free

    if free < limits.min_free_bytes + extra:
        raise AcquisitionError("INSUFFICIENT_DISK_SPACE")


def _check_cancel(cancelled):
    if cancelled is not None and cancelled():
        raise AcquisitionCancelled("ACQUISITION_CANCELLED")


def _request(url, timeout, opener):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "WebTradeBacktest/1.0",
            "Accept-Encoding": "identity",
        },
    )

    return opener(request, timeout=timeout)


def _download(
    url,
    destination,
    limits,
    checkpoint,
    opener,
):
    checkpoint()

    with _request(
        url + ".CHECKSUM",
        limits.timeout,
        opener,
    ) as response:
        payload = response.read(4097)

    if len(payload) > 4096:
        raise AcquisitionError("CHECKSUM_RESPONSE_TOO_LARGE")

    fields = payload.decode("ascii").strip().split()

    if not fields or not re.fullmatch(
        r"[0-9a-fA-F]{64}", fields[0]
    ):
        raise AcquisitionError("INVALID_ARCHIVE_CHECKSUM")

    expected = fields[0].lower()

    if len(fields) > 1:
        expected_name = url.rsplit("/", 1)[-1]

        if fields[1].lstrip("*") != expected_name:
            raise AcquisitionError("CHECKSUM_FILENAME_MISMATCH")

    digest = hashlib.sha256()
    total = 0

    with _request(
        url,
        limits.timeout,
        opener,
    ) as response:
        with destination.open("wb") as output:
            while True:
                checkpoint()

                chunk = response.read(
                    limits.buffer_bytes
                )

                if not chunk:
                    break

                total += len(chunk)

                if total > limits.max_zip_bytes:
                    raise AcquisitionError(
                        "COMPRESSED_ARCHIVE_LIMIT"
                    )

                _check_disk(
                    destination.parent,
                    limits,
                    len(chunk),
                )

                output.write(chunk)
                digest.update(chunk)

    checkpoint()

    actual = digest.hexdigest()

    if actual != expected:
        raise AcquisitionError("ARCHIVE_CHECKSUM_MISMATCH")

    return actual, total


def _parse_row(raw, start_ms, end_ms):
    from ..GoldenFib.goldenfibo.metrics.trade_vap import (
        AggTrade,
    )

    parts = raw.decode("ascii").strip().split(",")

    if len(parts) not in {7, 8}:
        raise AcquisitionError("INVALID_ARCHIVE_COLUMN_COUNT")

    try:
        agg_id = int(parts[0])
        price = float(parts[1])
        quantity = float(parts[2])
        first_id = int(parts[3])
        last_id = int(parts[4])
        timestamp = int(parts[5])
    except ValueError as exc:
        raise AcquisitionError(
            "INVALID_ARCHIVE_NUMERIC_FIELD"
        ) from exc

    if not start_ms <= timestamp <= end_ms:
        if start_ms <= timestamp // 1000 <= end_ms:
            timestamp //= 1000
        else:
            raise AcquisitionError(
                "ARCHIVE_TIMESTAMP_OUTSIDE_DAY"
            )

    if (
        agg_id < 0
        or first_id < 0
        or last_id < first_id
        or not math.isfinite(price)
        or not math.isfinite(quantity)
        or price <= 0
        or quantity <= 0
    ):
        raise AcquisitionError("INVALID_ARCHIVE_TRADE")

    maker = parts[6].strip().lower()

    if maker not in {"true", "false"}:
        raise AcquisitionError("INVALID_MAKER_SIDE")

    return AggTrade(
        agg_id=agg_id,
        price=price,
        qty=quantity,
        ts_ms=timestamp,
        first_trade_id=first_id,
        last_trade_id=last_id,
        id_domain="aggtrade",
        buyer_is_maker=maker == "true",
    )



def _validate_zip_directory(path: Path):
    """Bound ZIP metadata before ZipFile loads it.

    Binance daily archives are expected to contain one CSV.
    ZIP64 is deliberately unsupported by this initial reader.
    """
    with path.open("rb") as handle:
        handle.seek(0, 2)
        size = handle.tell()
        tail_size = min(size, 65557)
        handle.seek(size - tail_size)
        tail = handle.read(tail_size)

    offset = tail.rfind(bytes.fromhex("504b0506"))

    if offset < 0 or len(tail) - offset < 22:
        raise zipfile.BadZipFile(
            "Missing ZIP end-of-central-directory"
        )

    (
        signature,
        disk,
        directory_disk,
        disk_entries,
        entries,
        directory_size,
        directory_offset,
        comment_size,
    ) = struct.unpack_from(
        "<4s4H2LH", tail, offset
    )

    if offset + 22 + comment_size != len(tail):
        raise AcquisitionError(
            "INVALID_ZIP_DIRECTORY"
        )

    if disk or directory_disk:
        raise AcquisitionError(
            "MULTIDISK_ZIP_UNSUPPORTED"
        )

    if entries != 1 or disk_entries != 1:
        raise AcquisitionError(
            "UNEXPECTED_ARCHIVE_MEMBERS"
        )

    if directory_size > 65536:
        raise AcquisitionError(
            "ZIP_DIRECTORY_LIMIT"
        )

    eocd_offset = size - tail_size + offset

    # ZipFile independently checks for a ZIP64 locator
    # immediately before the ordinary EOCD.
    if eocd_offset >= 20:
        with path.open("rb") as handle:
            handle.seek(eocd_offset - 20)
            locator_signature = handle.read(4)

        if locator_signature == bytes.fromhex("504b0607"):
            raise AcquisitionError("ZIP64_UNSUPPORTED")

    if (
        directory_size < 46
        or directory_offset + directory_size
        != eocd_offset
    ):
        raise AcquisitionError(
            "INVALID_ZIP_DIRECTORY"
        )


def _verify_batch(cache_path, market, symbol, batch):
    """Verify persisted trades against the incoming batch.

    Existing conflicting IDs must never be treated as
    successful idempotent ingestion.
    """
    from contextlib import closing

    with closing(sqlite3.connect(
        str(cache_path), timeout=30
    )) as conn:
        for trade in batch:
            existing = conn.execute(
                """
                SELECT price, quantity,
                       first_trade_id, last_trade_id,
                       timestamp_ms, buyer_is_maker,
                       id_domain
                FROM agg_trades
                WHERE market = ?
                  AND symbol = ?
                  AND agg_trade_id = ?
                """,
                (market, symbol, trade.agg_id),
            ).fetchone()

            expected = (
                trade.price,
                trade.qty,
                trade.first_trade_id,
                trade.last_trade_id,
                trade.ts_ms,
                int(trade.buyer_is_maker),
                "aggtrade",
            )

            if existing is None:
                raise AcquisitionError(
                    "ARCHIVE_TRADE_NOT_PERSISTED"
                )

            actual = (
                float(existing[0]),
                float(existing[1]),
                existing[2],
                existing[3],
                existing[4],
                existing[5],
                existing[6],
            )

            if actual != expected:
                raise AcquisitionError(
                    "CONFLICTING_ARCHIVE_TRADE:"
                    f"{trade.agg_id}"
                )


def ingest_archive_day(
    cache,
    market: str,
    symbol: str,
    day: str,
    *,
    limits: ArchiveLimits | None = None,
    cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[dict], None] | None = None,
    opener=None,
) -> ArchiveResult:
    """Download and ingest one completed UTC day.

    Partial rows may remain after interruption.
    No coverage is recorded here, even on success.
    """
    limits = limits or ArchiveLimits()
    opener = opener or urllib.request.urlopen

    market, symbol, start_ms, end_ms = _identity(
        market, symbol, day
    )

    from .reconcile import TradeDigest

    digest = TradeDigest(
        market, symbol, start_ms, end_ms
    )

    url = archive_url(market, symbol, day)

    deadline = time.monotonic() + limits.max_seconds

    def checkpoint():
        _check_cancel(cancelled)

        if time.monotonic() >= deadline:
            raise AcquisitionError(
                "ACQUISITION_DEADLINE_EXCEEDED"
            )

    checkpoint()

    directory = paths.private_directory(
        paths.goldenfib_data_dir() / "downloads"
    )

    cache_path = paths.validate_local_path(
        Path(cache.path)
    )

    _check_disk(directory, limits)
    _check_disk(cache_path.parent, limits)

    parsed = 0
    inserted = 0
    batch = []
    previous_id = None
    previous_ts = None

    def flush():
        nonlocal inserted

        checkpoint()

        if not batch:
            return

        _check_disk(
            cache_path.parent,
            limits,
            64 << 20,
        )

        inserted += cache.insert_trades(
            market,
            symbol,
            batch,
            source="portable-archive-v1",
        )

        _verify_batch(
            cache_path, market, symbol, batch
        )

        batch.clear()

        if on_progress is not None:
            on_progress({
                "stage": "archive_ingestion",
                "day": day,
                "parsed_rows": parsed,
                "inserted_rows": inserted,
            })

    with tempfile.TemporaryDirectory(
        prefix="aggtrade-",
        dir=directory,
    ) as temporary:
        destination = Path(temporary) / "archive.zip"

        checksum, compressed_bytes = _download(
            url,
            destination,
            limits,
            checkpoint,
            opener,
        )

        _validate_zip_directory(destination)

        with zipfile.ZipFile(destination) as archive:
            members = [
                item for item in archive.infolist()
                if not item.is_dir()
            ]

            if len(members) != 1:
                raise AcquisitionError(
                    "UNEXPECTED_ARCHIVE_MEMBERS"
                )

            member = members[0]

            expected_csv = (
                f"{symbol}-aggTrades-{day}.csv"
            )

            if member.filename != expected_csv:
                raise AcquisitionError(
                    "UNEXPECTED_ARCHIVE_FILENAME"
                )

            if member.file_size > limits.max_csv_bytes:
                raise AcquisitionError(
                    "DECOMPRESSED_ARCHIVE_LIMIT"
                )

            consumed = 0
            first_line = True

            with archive.open(member) as stream:
                while True:
                    checkpoint()

                    raw = stream.readline(
                        limits.max_line_bytes + 1
                    )

                    if not raw:
                        break

                    consumed += len(raw)

                    if len(raw) > limits.max_line_bytes:
                        raise AcquisitionError(
                            "ARCHIVE_LINE_LIMIT"
                        )

                    if consumed > limits.max_csv_bytes:
                        raise AcquisitionError(
                            "DECOMPRESSED_ARCHIVE_LIMIT"
                        )

                    if first_line:
                        first_line = False

                        header = raw.strip().lower()

                        if header.startswith(
                            b"agg_trade_id,price,quantity,"
                            b"first_trade_id,last_trade_id,"
                            b"transact_time,is_buyer_maker"
                        ):
                            continue

                    trade = _parse_row(
                        raw, start_ms, end_ms
                    )

                    if previous_id is not None:
                        if trade.agg_id <= previous_id:
                            raise AcquisitionError(
                                "ARCHIVE_ID_ORDER_ERROR"
                            )

                        if trade.ts_ms < previous_ts:
                            raise AcquisitionError(
                                "ARCHIVE_TIME_ORDER_ERROR"
                            )

                    previous_id = trade.agg_id
                    previous_ts = trade.ts_ms

                    digest.add_trade(trade)
                    batch.append(trade)
                    parsed += 1

                    if len(batch) >= limits.batch_size:
                        flush()

            if consumed != member.file_size:
                raise AcquisitionError(
                    "ARCHIVE_SIZE_MISMATCH"
                )

        if parsed == 0:
            raise AcquisitionError("EMPTY_ARCHIVE")

        flush()
        checkpoint()

    return ArchiveResult(
        market=market,
        symbol=symbol,
        day=day,
        start_ms=start_ms,
        end_ms=end_ms,
        sha256=checksum,
        compressed_bytes=compressed_bytes,
        parsed_rows=parsed,
        inserted_rows=inserted,
        fingerprint=digest.result(),
    )
