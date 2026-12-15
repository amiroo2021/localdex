"""Bounded deterministic aggregate-trade reconciliation.

Fingerprints describe normalized persisted trade values,
not the original exchange archive bytes.

This module does not certify coverage.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import struct

from dataclasses import dataclass

from . import coverage
from .archive import AcquisitionError


FINGERPRINT_VERSION = 1
MAX_INT = (1 << 63) - 1


@dataclass(frozen=True)
class TradeFingerprint:
    version: int
    count: int
    sha256: str
    first_id: int | None
    last_id: int | None


def _integer(value):
    if type(value) is not int:
        raise AcquisitionError(
            "INVALID_FINGERPRINT_INTEGER"
        )

    if not 0 <= value <= MAX_INT:
        raise AcquisitionError(
            "INVALID_FINGERPRINT_INTEGER"
        )

    return value


def _number(value):
    if isinstance(value, bool):
        raise AcquisitionError(
            "INVALID_FINGERPRINT_NUMBER"
        )

    try:
        result = float(value)
    except (
        ValueError,
        TypeError,
        OverflowError,
    ) as exc:
        raise AcquisitionError(
            "INVALID_FINGERPRINT_NUMBER"
        ) from exc

    if not math.isfinite(result) or result <= 0:
        raise AcquisitionError(
            "INVALID_FINGERPRINT_NUMBER"
        )

    return result


class TradeDigest:
    """Incremental digest using constant auxiliary memory."""

    def __init__(
        self,
        market,
        symbol,
        start_ms,
        end_ms,
    ):
        self.market, self.symbol = (
            coverage._identity(market, symbol)
        )

        self.start_ms, self.end_ms = (
            coverage._interval(start_ms, end_ms)
        )

        self._hash = hashlib.sha256()

        identity = json.dumps(
            [
                FINGERPRINT_VERSION,
                self.market,
                self.symbol,
                self.start_ms,
                self.end_ms,
            ],
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")

        self._hash.update(
            b"PORTABLE-AGGTRADE\0"
        )

        self._hash.update(identity)
        self._hash.update(b"\0")

        self.count = 0
        self.first_id = None
        self.last_id = None
        self.last_timestamp = None

    def add(
        self,
        agg_id,
        price,
        qty,
        first_trade_id,
        last_trade_id,
        timestamp_ms,
        buyer_is_maker,
        id_domain,
    ):
        agg_id = _integer(agg_id)
        first_trade_id = _integer(first_trade_id)
        last_trade_id = _integer(last_trade_id)
        timestamp_ms = _integer(timestamp_ms)

        price = _number(price)
        qty = _number(qty)

        if first_trade_id > last_trade_id:
            raise AcquisitionError(
                "INVALID_FINGERPRINT_RAW_RANGE"
            )

        if id_domain != "aggtrade":
            raise AcquisitionError(
                "UNEXPECTED_TRADE_DOMAIN"
            )

        if (
            type(buyer_is_maker) not in (int, bool)
            or buyer_is_maker not in (0, 1)
        ):
            raise AcquisitionError(
                "INVALID_FINGERPRINT_MAKER_SIDE"
            )

        if not (
            self.start_ms
            <= timestamp_ms
            <= self.end_ms
        ):
            raise AcquisitionError(
                "FINGERPRINT_TIMESTAMP_OUTSIDE_RANGE"
            )

        if (
            self.last_id is not None
            and agg_id <= self.last_id
        ):
            raise AcquisitionError(
                "FINGERPRINT_ID_ORDER_ERROR"
            )

        if (
            self.last_timestamp is not None
            and timestamp_ms < self.last_timestamp
        ):
            raise AcquisitionError(
                "FINGERPRINT_TIME_ORDER_ERROR"
            )

        payload = struct.pack(
            ">QddQQQB",
            agg_id,
            price,
            qty,
            first_trade_id,
            last_trade_id,
            timestamp_ms,
            int(buyer_is_maker),
        )

        self._hash.update(payload)

        if self.first_id is None:
            self.first_id = agg_id

        self.last_id = agg_id
        self.last_timestamp = timestamp_ms
        self.count += 1

    def add_trade(self, trade):
        self.add(
            trade.agg_id,
            trade.price,
            trade.qty,
            trade.first_trade_id,
            trade.last_trade_id,
            trade.ts_ms,
            trade.buyer_is_maker,
            trade.id_domain,
        )

    def result(self):
        return TradeFingerprint(
            version=FINGERPRINT_VERSION,
            count=self.count,
            sha256=self._hash.hexdigest(),
            first_id=self.first_id,
            last_id=self.last_id,
        )


def fingerprint_persisted(
    conn,
    market,
    symbol,
    start_ms,
    end_ms,
    *,
    batch_size=2000,
    cancelled=None,
):
    """Fingerprint all persisted rows in an inclusive interval.

    Raw-trade rows are deliberately rejected because the
    upstream analytics can include them in its aggregation.

    The caller owns the database transaction.
    """

    if (
        type(batch_size) is not int
        or not 1 <= batch_size <= 10000
    ):
        raise ValueError(
            "INVALID_RECONCILIATION_BATCH_SIZE"
        )

    digest = TradeDigest(
        market,
        symbol,
        start_ms,
        end_ms,
    )

    coverage._check_cancel(cancelled)

    cursor = conn.execute(
        """
        SELECT
            agg_trade_id,
            price,
            quantity,
            first_trade_id,
            last_trade_id,
            timestamp_ms,
            buyer_is_maker,
            id_domain
        FROM agg_trades
        WHERE market = ?
          AND symbol = ?
          AND timestamp_ms BETWEEN ? AND ?
        ORDER BY agg_trade_id
        """,
        (
            digest.market,
            digest.symbol,
            digest.start_ms,
            digest.end_ms,
        ),
    )

    try:
        while True:
            coverage._check_cancel(cancelled)

            rows = cursor.fetchmany(batch_size)

            if not rows:
                break

            for row in rows:
                digest.add(*row)

        coverage._check_cancel(cancelled)

        return digest.result()

    finally:
        cursor.close()


def assert_reconciled(expected, actual):
    """Reject any difference in normalized trade evidence."""

    for fingerprint in (expected, actual):
        if not isinstance(
            fingerprint, TradeFingerprint
        ):
            raise AcquisitionError(
                "INVALID_TRADE_FINGERPRINT"
            )

        if (
            fingerprint.version
            != FINGERPRINT_VERSION
            or type(fingerprint.count) is not int
            or fingerprint.count < 0
            or not re.fullmatch(
                r"[0-9a-f]{64}",
                fingerprint.sha256,
            )
        ):
            raise AcquisitionError(
                "INVALID_TRADE_FINGERPRINT"
            )

    if expected.count != actual.count:
        raise AcquisitionError(
            "RECONCILIATION_COUNT_MISMATCH"
        )

    if expected != actual:
        raise AcquisitionError(
            "RECONCILIATION_FINGERPRINT_MISMATCH"
        )
