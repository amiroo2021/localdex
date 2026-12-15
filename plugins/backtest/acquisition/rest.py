"""Bounded public Binance aggregate-trade REST acquisition.

This module does not submit orders or certify cache coverage.
Incomplete acquisition raises an explicit error.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import stat
import time
import urllib.error
import urllib.parse
import urllib.request

from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path

import paths

from .archive import (
    AcquisitionError,
    AcquisitionCancelled,
    _verify_batch,
)


_ENDPOINTS = {
    "spot": "https://api.binance.com/api/v3/aggTrades",
    "futures": "https://fapi.binance.com/fapi/v1/aggTrades",
}

_HOUR_MS = 3600000
_TWO_DAYS_MS = 172800000


@dataclass(frozen=True)
class RestLimits:
    page_size: int = 1000
    max_pages: int = 5000
    max_requests: int = 5100
    max_response_bytes: int = 2 << 20
    min_free_bytes: int = 1 << 30
    timeout: float = 30.0
    max_seconds: float = 1800.0
    pause_s: float = 0.5
    max_retries: int = 3
    max_retry_wait_s: float = 120.0
    settlement_delay_ms: int = 60000
    verify_start_boundary: bool = True

    def __post_init__(self):
        if type(self.verify_start_boundary) is not bool:
            raise ValueError('INVALID_BOUNDARY_POLICY')

        for name in (
            "page_size",
            "max_pages",
            "max_requests",
            "max_response_bytes",
        ):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"INVALID_LIMIT:{name}")

        if self.page_size > 1000:
            raise ValueError("PAGE_SIZE_LIMIT")

        for name in (
            "min_free_bytes",
            "max_retries",
            "settlement_delay_ms",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"INVALID_LIMIT:{name}")

        for name in (
            "timeout",
            "max_seconds",
            "max_retry_wait_s",
        ):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"INVALID_LIMIT:{name}")

        if (
            not math.isfinite(self.pause_s)
            or self.pause_s < 0
        ):
            raise ValueError("INVALID_PAUSE")


@dataclass(frozen=True)
class RestResult:
    market: str
    symbol: str
    start_ms: int
    end_ms: int
    pages: int
    requests: int
    parsed_rows: int
    inserted_rows: int
    first_trade_id: int | None
    last_trade_id: int | None
    boundary_trade_id: int
    boundary_timestamp_ms: int
    completion_reason: str
    start_boundary_verified: bool
    preceding_trade_id: int | None
    preceding_timestamp_ms: int | None
    fingerprint: "TradeFingerprint"


def _identity(market, symbol):
    if market not in _ENDPOINTS:
        raise ValueError("INVALID_MARKET")

    if not isinstance(symbol, str):
        raise ValueError("INVALID_SYMBOL")

    symbol = symbol.strip().upper()

    if not re.fullmatch(r"[A-Z0-9]{2,40}", symbol):
        raise ValueError("INVALID_SYMBOL")

    return market, symbol


def _integer(value):
    if type(value) is not int:
        raise AcquisitionError("INVALID_REST_INTEGER")

    if not 0 <= value <= 9223372036854775807:
        raise AcquisitionError("INVALID_REST_INTEGER")

    return value


def _parse_trade(row):
    from ..GoldenFib.goldenfibo.marketdata.binance_agg_trades import (
        AggTrade,
    )

    if not isinstance(row, dict):
        raise AcquisitionError("INVALID_REST_ROW")

    required = {"a", "p", "q", "f", "l", "T", "m"}

    if not required.issubset(row):
        raise AcquisitionError("MISSING_REST_FIELDS")

    if type(row["m"]) is not bool:
        raise AcquisitionError("INVALID_MAKER_SIDE")

    if (
        not isinstance(row["p"], str)
        or not isinstance(row["q"], str)
    ):
        raise AcquisitionError("INVALID_REST_NUMERIC_FIELD")

    try:
        price = float(row["p"])
        qty = float(row["q"])
    except (ValueError, OverflowError) as exc:
        raise AcquisitionError(
            "INVALID_REST_NUMERIC_FIELD"
        ) from exc

    if (
        not math.isfinite(price)
        or not math.isfinite(qty)
        or price <= 0
        or qty <= 0
    ):
        raise AcquisitionError("INVALID_REST_TRADE")

    agg_id = _integer(row["a"])
    first_id = _integer(row["f"])
    last_id = _integer(row["l"])
    timestamp = _integer(row["T"])

    if first_id > last_id:
        raise AcquisitionError("INVALID_RAW_TRADE_RANGE")

    return AggTrade(
        agg_id=agg_id,
        price=price,
        qty=qty,
        first_trade_id=first_id,
        last_trade_id=last_id,
        ts_ms=timestamp,
        buyer_is_maker=row["m"],
        id_domain="aggtrade",
    )


def _retry_delay(headers, fallback):
    value = (
        headers.get("Retry-After")
        if headers is not None
        else None
    )

    if value is None:
        return fallback

    try:
        delay = float(value)
    except (ValueError, TypeError):
        try:
            delay = (
                parsedate_to_datetime(value).timestamp()
                - time.time()
            )
        except (ValueError, TypeError, OverflowError):
            raise AcquisitionError(
                "INVALID_RETRY_AFTER"
            )

    if not math.isfinite(delay):
        raise AcquisitionError("INVALID_RETRY_AFTER")

    return max(0.0, delay)



def _validate_cache_path(cache):
    target = paths.validate_local_path(
        Path(cache.path)
    )

    expected = paths.goldenfib_data_dir() / "aggtrades.sqlite"

    if target != expected:
        raise AcquisitionError("INVALID_REST_CACHE_PATH")

    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = paths.validate_local_path(
            Path(str(target) + suffix)
        )

        try:
            info = candidate.lstat()
        except FileNotFoundError:
            if not suffix:
                raise AcquisitionError("REST_CACHE_MISSING")
            continue

        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
        ):
            raise AcquisitionError("UNSAFE_REST_CACHE_FILE")

    return target


def ingest_rest_range(
    cache,
    market: str,
    symbol: str,
    start_ms: int,
    end_ms: int,
    *,
    limits: RestLimits | None = None,
    cancelled=None,
    on_progress=None,
    opener=None,
    now_ms=None,
):
    """Acquire one inclusive interval of at most one hour.

    Successful completion requires observing a trade strictly
    beyond the requested end.

    An empty response is not accepted as proof of coverage.
    Start-boundary evidence is verified by default.
    Provider compatibility still requires qualification.
    """

    market, symbol = _identity(market, symbol)
    limits = limits or RestLimits()
    opener = opener or urllib.request.urlopen

    if (
        type(start_ms) is not int
        or type(end_ms) is not int
        or start_ms < 0
        or end_ms < start_ms
        or end_ms - start_ms >= _HOUR_MS
    ):
        raise ValueError("INVALID_REST_INTERVAL")

    now = (
        int(time.time() * 1000)
        if now_ms is None
        else now_ms
    )

    if type(now) is not int or now < 0:
        raise ValueError("INVALID_NOW")

    if end_ms > now - limits.settlement_delay_ms:
        raise AcquisitionError("UNSETTLED_REST_INTERVAL")

    if (
        market == "futures"
        and start_ms < now - _TWO_DAYS_MS
    ):
        raise AcquisitionError("FUTURES_REST_HISTORY_LIMIT")

    from .reconcile import TradeDigest

    digest = TradeDigest(
        market, symbol, start_ms, end_ms
    )

    cache_path = _validate_cache_path(cache)
    deadline = time.monotonic() + limits.max_seconds

    requests = 0
    pages = 0
    parsed_rows = 0
    inserted_rows = 0

    first_id = None
    last_id = None
    previous_id = None
    previous_ts = None
    start_boundary_verified = False
    preceding_trade_id = None
    preceding_timestamp_ms = None

    def checkpoint():
        if cancelled is not None and cancelled():
            raise AcquisitionCancelled(
                "REST_ACQUISITION_CANCELLED"
            )

        if time.monotonic() >= deadline:
            raise AcquisitionError("REST_DEADLINE_EXCEEDED")

        if (
            market == "futures"
            and now_ms is None
            and start_ms
            < int(time.time() * 1000) - _TWO_DAYS_MS
        ):
            raise AcquisitionError(
                "FUTURES_REST_HISTORY_LIMIT"
            )

    def check_disk():
        if (
            shutil.disk_usage(cache_path.parent).free
            < limits.min_free_bytes
        ):
            raise AcquisitionError(
                "INSUFFICIENT_DISK_SPACE"
            )

    def wait(seconds):
        until = time.monotonic() + seconds

        while True:
            checkpoint()

            remaining = until - time.monotonic()

            if remaining <= 0:
                return

            time.sleep(min(0.25, remaining))

    def fetch(params):
        nonlocal requests

        url = (
            _ENDPOINTS[market]
            + "?"
            + urllib.parse.urlencode(params)
        )

        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "WebTradeBacktest/1.0",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
        )

        for attempt in range(limits.max_retries + 1):
            checkpoint()
            check_disk()

            if requests >= limits.max_requests:
                raise AcquisitionError(
                    "REST_REQUEST_BUDGET_EXHAUSTED"
                )

            if requests:
                wait(limits.pause_s)

            requests += 1

            timeout = min(
                limits.timeout,
                max(0.001, deadline - time.monotonic()),
            )

            try:
                with opener(
                    request, timeout=timeout
                ) as response:
                    body = bytearray()

                    while True:
                        checkpoint()

                        remaining = (
                            limits.max_response_bytes
                            - len(body)
                        )

                        chunk = response.read(
                            min(65536, remaining + 1)
                        )

                        if not chunk:
                            break

                        body.extend(chunk)

                        if (
                            len(body)
                            > limits.max_response_bytes
                        ):
                            raise AcquisitionError(
                                "REST_RESPONSE_SIZE_LIMIT"
                            )

                try:
                    data = json.loads(body)
                except (
                    ValueError,
                    UnicodeError,
                    RecursionError,
                ) as exc:
                    raise AcquisitionError(
                        "INVALID_REST_JSON"
                    ) from exc

                if not isinstance(data, list):
                    raise AcquisitionError(
                        "INVALID_REST_PAYLOAD"
                    )

                if len(data) > limits.page_size:
                    raise AcquisitionError(
                        "REST_PAGE_SIZE_LIMIT"
                    )

                return data

            except urllib.error.HTTPError as exc:
                status = exc.code

                try:
                    if status == 418:
                        raise AcquisitionError(
                            "BINANCE_IP_BANNED"
                        ) from exc

                    if status not in {
                        429, 500, 502, 503, 504
                    }:
                        raise AcquisitionError(
                            f"REST_HTTP_ERROR:{status}"
                        ) from exc

                    delay = _retry_delay(
                        exc.headers,
                        min(30.0, 2.0 ** attempt),
                    )
                finally:
                    exc.close()

                if attempt >= limits.max_retries:
                    raise AcquisitionError(
                        "REST_RETRY_EXHAUSTED"
                    ) from exc

                if delay > limits.max_retry_wait_s:
                    raise AcquisitionError(
                        "REST_RETRY_WAIT_LIMIT"
                    ) from exc

                wait(delay)

            except (
                urllib.error.URLError,
                TimeoutError,
                ConnectionError,
            ) as exc:
                if attempt >= limits.max_retries:
                    raise AcquisitionError(
                        "REST_TRANSPORT_RETRY_EXHAUSTED"
                    ) from exc

                delay = min(30.0, 2.0 ** attempt)

                if delay > limits.max_retry_wait_s:
                    raise AcquisitionError(
                        "REST_RETRY_WAIT_LIMIT"
                    ) from exc

                wait(delay)

        raise AcquisitionError("REST_RETRY_EXHAUSTED")

    checkpoint()
    check_disk()

    params = {
        "symbol": symbol,
        "limit": limits.page_size,
        "startTime": start_ms,
        "endTime": start_ms + _HOUR_MS - 1,
    }

    params["endTime"] = min(
        params["endTime"],
        now - limits.settlement_delay_ms,
    )

    while pages < limits.max_pages:
        checkpoint()

        raw_page = fetch(params)
        pages += 1

        if not raw_page:
            raise AcquisitionError(
                "REST_END_BOUNDARY_UNVERIFIED"
            )


        if pages == 1 and limits.verify_start_boundary:
            first_trade = _parse_trade(raw_page[0])

            if first_trade.ts_ms < start_ms:
                raise AcquisitionError(
                    "REST_TRADE_BEFORE_START"
                )

            if first_trade.agg_id == 0:
                start_boundary_verified = True

            else:
                preceding = fetch({
                    "symbol": symbol,
                    "limit": 1,
                    "fromId": first_trade.agg_id - 1,
                })

                if len(preceding) != 1:
                    raise AcquisitionError(
                        "REST_START_BOUNDARY_UNVERIFIED"
                    )

                predecessor = _parse_trade(preceding[0])

                if (
                    predecessor.agg_id
                    != first_trade.agg_id - 1
                ):
                    raise AcquisitionError(
                        "REST_START_BOUNDARY_ID_MISMATCH"
                    )

                if predecessor.ts_ms >= start_ms:
                    raise AcquisitionError(
                        "REST_START_BOUNDARY_INCOMPLETE"
                    )

                preceding_trade_id = predecessor.agg_id
                preceding_timestamp_ms = predecessor.ts_ms
                start_boundary_verified = True

        batch = []
        boundary = None

        for raw in raw_page:
            checkpoint()
            trade = _parse_trade(raw)

            if trade.ts_ms < start_ms:
                raise AcquisitionError(
                    "REST_TRADE_BEFORE_START"
                )

            if previous_id is not None:
                if trade.agg_id <= previous_id:
                    raise AcquisitionError(
                        "REST_ID_ORDER_ERROR"
                    )

                if trade.agg_id != previous_id + 1:
                    raise AcquisitionError(
                        "REST_ID_GAP"
                    )

                if trade.ts_ms < previous_ts:
                    raise AcquisitionError(
                        "REST_TIME_ORDER_ERROR"
                    )

            previous_id = trade.agg_id
            previous_ts = trade.ts_ms

            if trade.ts_ms > end_ms:
                if boundary is None:
                    boundary = trade
                continue

            if first_id is None:
                first_id = trade.agg_id

            last_id = trade.agg_id
            digest.add_trade(trade)
            batch.append(trade)

        if batch:
            checkpoint()
            check_disk()

            inserted = cache.insert_trades(
                market,
                symbol,
                batch,
                source="rest",
            )

            _verify_batch(
                cache_path,
                market,
                symbol,
                batch,
            )

            parsed_rows += len(batch)
            inserted_rows += inserted

        if on_progress is not None:
            on_progress({
                "stage": "rest",
                "market": market,
                "symbol": symbol,
                "pages": pages,
                "requests": requests,
                "parsed_rows": parsed_rows,
                "inserted_rows": inserted_rows,
                "last_timestamp_ms": previous_ts,
            })

        checkpoint()

        if boundary is not None:
            return RestResult(
                market=market,
                symbol=symbol,
                start_ms=start_ms,
                end_ms=end_ms,
                pages=pages,
                requests=requests,
                parsed_rows=parsed_rows,
                inserted_rows=inserted_rows,
                first_trade_id=first_id,
                last_trade_id=last_id,
                boundary_trade_id=boundary.agg_id,
                boundary_timestamp_ms=boundary.ts_ms,
                completion_reason="END_BOUNDARY_OBSERVED",
                start_boundary_verified=start_boundary_verified,
                preceding_trade_id=preceding_trade_id,
                preceding_timestamp_ms=preceding_timestamp_ms,
                fingerprint=digest.result(),
            )

        params = {
            "symbol": symbol,
            "limit": limits.page_size,
            "fromId": previous_id + 1,
        }

    raise AcquisitionError(
        "REST_PAGE_BUDGET_EXHAUSTED"
    )
