"""Offline qualification of bounded REST acquisition."""

import io
import json
import urllib.error
import urllib.parse

from dataclasses import replace
from unittest.mock import Mock

import pytest

import paths

from plugins.backtest import service
from plugins.backtest.acquisition import rest as r


START = 1735689600000
END = START + 100
NOW = START + 3600000
SYMBOL = "BTCUSDT"

LIMITS = r.RestLimits(
    page_size=3,
    max_pages=10,
    max_requests=15,
    min_free_bytes=0,
    pause_s=0,
    max_retries=2,
    max_seconds=30,
    verify_start_boundary=False,
)


def trade(
    agg_id,
    timestamp=START,
    price="100",
    qty="2",
    maker=False,
):
    return {
        "a": agg_id,
        "p": price,
        "q": qty,
        "f": agg_id,
        "l": agg_id,
        "T": timestamp,
        "m": maker,
    }


def boundary(agg_id):
    return trade(agg_id, END + 1)


class FakeHTTP:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request, *, timeout):
        parsed = urllib.parse.urlparse(
            request.full_url
        )

        params = {
            key: values[0]
            for key, values in
            urllib.parse.parse_qs(
                parsed.query
            ).items()
        }

        self.requests.append({
            "host": parsed.netloc,
            "path": parsed.path,
            "params": params,
        })

        assert self.responses, (
            "Unexpected additional HTTP request"
        )

        response = self.responses.pop(0)

        if isinstance(response, Exception):
            raise response

        if isinstance(response, bytes):
            return io.BytesIO(response)

        return io.BytesIO(
            json.dumps(response).encode()
        )


@pytest.fixture
def cache(tmp_path, monkeypatch):
    root = tmp_path / "renamed-portable-dex"
    root.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: root,
    )

    return service.open_aggtrade_cache()


def ingest(cache, opener, **kwargs):
    kwargs.setdefault("limits", LIMITS)
    kwargs.setdefault("now_ms", NOW)

    market = kwargs.pop("market", "spot")
    start = kwargs.pop("start_ms", START)
    end = kwargs.pop("end_ms", END)

    return r.ingest_rest_range(
        cache,
        market,
        SYMBOL,
        start,
        end,
        opener=opener,
        **kwargs,
    )


def count(cache, market="spot"):
    return cache.query_trades_minmax(
        market, SYMBOL
    )[2]


def assert_no_coverage(cache, market="spot"):
    assert not cache.coverage_covers(
        market, SYMBOL, START, END
    )


def http_error(status, retry_after=None):
    headers = {}

    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)

    return urllib.error.HTTPError(
        "https://api.binance.com/api/v3/aggTrades",
        status,
        "synthetic HTTP error",
        headers,
        io.BytesIO(b""),
    )


def test_single_page_real_sqlite(cache):
    http = FakeHTTP([
        trade(1, START, "100", "2", False),
        trade(2, END, "120", "3", True),
        boundary(3),
    ])

    result = ingest(cache, http)

    assert result.pages == 1
    assert result.requests == 1
    assert result.parsed_rows == 2
    assert result.inserted_rows == 2
    assert result.first_trade_id == 1
    assert result.last_trade_id == 2
    assert result.boundary_trade_id == 3
    assert result.boundary_timestamp_ms == END + 1

    assert result.completion_reason == (
        "END_BOUNDARY_OBSERVED"
    )

    assert count(cache) == 2

    metrics = cache.aggregate_aggressive_metrics(
        "spot", SYMBOL, START, END
    )

    assert metrics["buy_qty"] == pytest.approx(2)
    assert metrics["sell_qty"] == pytest.approx(3)
    assert metrics["buy_vwap"] == pytest.approx(100)
    assert metrics["sell_vwap"] == pytest.approx(120)

    assert_no_coverage(cache)


def test_same_millisecond_pagination(cache):
    http = FakeHTTP(
        [
            trade(10),
            trade(11),
            trade(12),
        ],
        [
            trade(13),
            trade(14),
            trade(15),
        ],
        [
            trade(16, END),
            boundary(17),
        ],
    )

    result = ingest(cache, http)

    assert result.pages == 3
    assert result.parsed_rows == 7
    assert count(cache) == 7

    assert http.requests[0]["params"][
        "startTime"
    ] == str(START)

    assert http.requests[1]["params"] == {
        "symbol": SYMBOL,
        "limit": "3",
        "fromId": "13",
    }

    assert http.requests[2]["params"][
        "fromId"
    ] == "16"

    assert_no_coverage(cache)


def test_short_page_does_not_stop_pagination(cache):
    http = FakeHTTP(
        [trade(1)],
        [trade(2)],
        [boundary(3)],
    )

    result = ingest(cache, http)

    assert result.pages == 3
    assert result.parsed_rows == 2
    assert count(cache) == 2


def test_futures_endpoint(cache):
    http = FakeHTTP([
        trade(1),
        boundary(2),
    ])

    result = ingest(
        cache,
        http,
        market="futures",
    )

    assert result.market == "futures"

    assert http.requests[0]["host"] == (
        "fapi.binance.com"
    )

    assert http.requests[0]["path"] == (
        "/fapi/v1/aggTrades"
    )

    assert count(cache, "futures") == 1
    assert count(cache, "spot") == 0
    assert_no_coverage(cache, "futures")


def test_repeated_ingestion(cache):
    first = ingest(
        cache,
        FakeHTTP([trade(1), boundary(2)]),
    )

    second = ingest(
        cache,
        FakeHTTP([trade(1), boundary(2)]),
    )

    assert first.inserted_rows == 1
    assert second.inserted_rows == 0
    assert count(cache) == 1


def test_conflicting_existing_trade(cache):
    ingest(
        cache,
        FakeHTTP([trade(1), boundary(2)]),
    )

    with pytest.raises(
        r.AcquisitionError,
        match="CONFLICTING_ARCHIVE_TRADE",
    ):
        ingest(
            cache,
            FakeHTTP([
                trade(1, price="999"),
                boundary(2),
            ]),
        )

    assert count(cache) == 1
    assert_no_coverage(cache)


def test_empty_first_page_unverified(cache):
    with pytest.raises(
        r.AcquisitionError,
        match="REST_END_BOUNDARY_UNVERIFIED",
    ):
        ingest(cache, FakeHTTP([]))

    assert count(cache) == 0
    assert_no_coverage(cache)


def test_empty_continuation_unverified(cache):
    with pytest.raises(
        r.AcquisitionError,
        match="REST_END_BOUNDARY_UNVERIFIED",
    ):
        ingest(
            cache,
            FakeHTTP([trade(1)], []),
        )

    assert count(cache) == 1
    assert_no_coverage(cache)


def test_quiet_interval_with_boundary(cache):
    result = ingest(
        cache,
        FakeHTTP([boundary(100)]),
    )

    assert result.parsed_rows == 0
    assert result.first_trade_id is None
    assert result.last_trade_id is None
    assert result.boundary_trade_id == 100
    assert count(cache) == 0

    # End-boundary evidence alone is not coverage.
    assert_no_coverage(cache)


@pytest.mark.parametrize(
    "pages,error",
    [
        (
            [[trade(1), trade(3)]],
            "REST_ID_GAP",
        ),
        (
            [[trade(1)], [trade(3)]],
            "REST_ID_GAP",
        ),
        (
            [[trade(1)], [trade(1)]],
            "REST_ID_ORDER_ERROR",
        ),
        (
            [[trade(2), trade(1)]],
            "REST_ID_ORDER_ERROR",
        ),
        (
            [[trade(1, END), trade(2, START)]],
            "REST_TIME_ORDER_ERROR",
        ),
        (
            [[trade(1, START - 1)]],
            "REST_TRADE_BEFORE_START",
        ),
    ],
)
def test_invalid_pagination(cache, pages, error):
    with pytest.raises(
        r.AcquisitionError,
        match=error,
    ):
        ingest(cache, FakeHTTP(*pages))

    assert_no_coverage(cache)


@pytest.mark.parametrize(
    "row,error",
    [
        (
            {"a": 1},
            "MISSING_REST_FIELDS",
        ),
        (
            trade(1, maker=None),
            "INVALID_MAKER_SIDE",
        ),
        (
            trade(1, maker="false"),
            "INVALID_MAKER_SIDE",
        ),
        (
            trade(1, price="NaN"),
            "INVALID_REST_TRADE",
        ),
        (
            trade(1, qty="inf"),
            "INVALID_REST_TRADE",
        ),
        (
            trade(1, qty="0"),
            "INVALID_REST_TRADE",
        ),
        (
            trade(1, price="invalid"),
            "INVALID_REST_NUMERIC_FIELD",
        ),
        (
            trade(1, price=100),
            "INVALID_REST_NUMERIC_FIELD",
        ),
        (
            trade(True),
            "INVALID_REST_INTEGER",
        ),
        (
            trade(-1),
            "INVALID_REST_INTEGER",
        ),
        (
            {**trade(1), "f": 10, "l": 9},
            "INVALID_RAW_TRADE_RANGE",
        ),
        (
            [1, "100", "2"],
            "INVALID_REST_ROW",
        ),
    ],
)
def test_invalid_trade_fields(cache, row, error):
    with pytest.raises(
        r.AcquisitionError,
        match=error,
    ):
        ingest(cache, FakeHTTP([row]))

    assert count(cache) == 0
    assert_no_coverage(cache)


@pytest.mark.parametrize(
    "payload,error",
    [
        (
            b"not-json",
            "INVALID_REST_JSON",
        ),
        (
            {"code": -1000},
            "INVALID_REST_PAYLOAD",
        ),
        (
            [trade(i) for i in range(4)],
            "REST_PAGE_SIZE_LIMIT",
        ),
    ],
)
def test_invalid_http_payload(cache, payload, error):
    with pytest.raises(
        r.AcquisitionError,
        match=error,
    ):
        ingest(cache, FakeHTTP(payload))

    assert count(cache) == 0
    assert_no_coverage(cache)


def test_response_size_limit(cache):
    with pytest.raises(
        r.AcquisitionError,
        match="REST_RESPONSE_SIZE_LIMIT",
    ):
        ingest(
            cache,
            FakeHTTP(b"x" * 100),
            limits=replace(
                LIMITS,
                max_response_bytes=32,
            ),
        )

    assert count(cache) == 0


def test_page_budget_exhausted(cache):
    with pytest.raises(
        r.AcquisitionError,
        match="REST_PAGE_BUDGET_EXHAUSTED",
    ):
        ingest(
            cache,
            FakeHTTP([trade(1)]),
            limits=replace(
                LIMITS,
                max_pages=1,
            ),
        )

    assert count(cache) == 1
    assert_no_coverage(cache)


def test_request_budget_exhausted(cache):
    http = FakeHTTP([trade(1)])

    with pytest.raises(
        r.AcquisitionError,
        match="REST_REQUEST_BUDGET_EXHAUSTED",
    ):
        ingest(
            cache,
            http,
            limits=replace(
                LIMITS,
                max_requests=1,
            ),
        )

    assert len(http.requests) == 1
    assert_no_coverage(cache)


def test_rate_limit_retry(cache):
    http = FakeHTTP(
        http_error(429, 0),
        [trade(1), boundary(2)],
    )

    result = ingest(cache, http)

    assert result.requests == 2
    assert result.pages == 1
    assert count(cache) == 1


def test_server_error_retry(cache):
    http = FakeHTTP(
        http_error(503, 0),
        [trade(1), boundary(2)],
    )

    result = ingest(cache, http)

    assert result.requests == 2
    assert result.parsed_rows == 1


def test_retry_exhausted(cache):
    http = FakeHTTP(
        http_error(429, 0),
        http_error(429, 0),
        http_error(429, 0),
    )

    with pytest.raises(
        r.AcquisitionError,
        match="REST_RETRY_EXHAUSTED",
    ):
        ingest(cache, http)

    assert len(http.requests) == 3
    assert count(cache) == 0


def test_ip_ban_not_retried(cache):
    http = FakeHTTP(http_error(418, 0))

    with pytest.raises(
        r.AcquisitionError,
        match="BINANCE_IP_BANNED",
    ):
        ingest(cache, http)

    assert len(http.requests) == 1


def test_excessive_retry_after(cache):
    http = FakeHTTP(http_error(429, 999))

    with pytest.raises(
        r.AcquisitionError,
        match="REST_RETRY_WAIT_LIMIT",
    ):
        ingest(cache, http)

    assert len(http.requests) == 1


def test_nonretryable_http_error(cache):
    http = FakeHTTP(http_error(400))

    with pytest.raises(
        r.AcquisitionError,
        match="REST_HTTP_ERROR:400",
    ):
        ingest(cache, http)

    assert len(http.requests) == 1


def test_transport_failure(cache):
    http = FakeHTTP(
        urllib.error.URLError("offline")
    )

    with pytest.raises(
        r.AcquisitionError,
        match="REST_TRANSPORT_RETRY_EXHAUSTED",
    ):
        ingest(
            cache,
            http,
            limits=replace(
                LIMITS,
                max_retries=0,
            ),
        )

    assert count(cache) == 0


def test_cancel_before_request(cache):
    http = Mock(
        side_effect=AssertionError(
            "Unexpected HTTP request"
        )
    )

    with pytest.raises(r.AcquisitionCancelled):
        ingest(
            cache,
            http,
            cancelled=lambda: True,
        )

    http.assert_not_called()


def test_cancel_and_resume(cache):
    progress = []

    with pytest.raises(r.AcquisitionCancelled):
        ingest(
            cache,
            FakeHTTP([trade(1), trade(2)]),
            on_progress=progress.append,
            cancelled=lambda: bool(progress),
        )

    assert count(cache) == 2
    assert_no_coverage(cache)

    result = ingest(
        cache,
        FakeHTTP(
            [trade(1), trade(2)],
            [trade(3), boundary(4)],
        ),
    )

    assert result.parsed_rows == 3
    assert result.inserted_rows == 1
    assert count(cache) == 3
    assert_no_coverage(cache)


def test_disk_reserve(cache, monkeypatch):
    monkeypatch.setattr(
        r.shutil,
        "disk_usage",
        lambda path: Mock(free=0),
    )

    http = Mock()

    with pytest.raises(
        r.AcquisitionError,
        match="INSUFFICIENT_DISK_SPACE",
    ):
        ingest(
            cache,
            http,
            limits=replace(
                LIMITS,
                min_free_bytes=1,
            ),
        )

    http.assert_not_called()


def test_old_futures_interval_rejected(cache):
    http = Mock()

    with pytest.raises(
        r.AcquisitionError,
        match="FUTURES_REST_HISTORY_LIMIT",
    ):
        ingest(
            cache,
            http,
            market="futures",
            now_ms=START + 3 * 86400000,
        )

    http.assert_not_called()


def test_unsettled_interval_rejected(cache):
    http = Mock()

    with pytest.raises(
        r.AcquisitionError,
        match="UNSETTLED_REST_INTERVAL",
    ):
        ingest(
            cache,
            http,
            now_ms=END + 1000,
        )

    http.assert_not_called()


@pytest.mark.parametrize(
    "start,end",
    [
        (-1, END),
        (END, START),
        (START, START + 3600000),
        (True, END),
    ],
)
def test_invalid_interval(cache, start, end):
    http = Mock()

    with pytest.raises(
        ValueError,
        match="INVALID_REST_INTERVAL",
    ):
        ingest(
            cache,
            http,
            start_ms=start,
            end_ms=end,
        )

    http.assert_not_called()


def test_bounded_insert_batches(cache, monkeypatch):
    original = cache.insert_trades
    sizes = []

    def tracked(market, symbol, trades, **kwargs):
        sizes.append(len(trades))

        return original(
            market, symbol, trades, **kwargs
        )

    monkeypatch.setattr(
        cache, "insert_trades", tracked
    )

    result = ingest(
        cache,
        FakeHTTP(
            [trade(1), trade(2), trade(3)],
            [trade(4), trade(5), trade(6)],
            [trade(7), boundary(8)],
        ),
    )

    assert result.parsed_rows == 7
    assert sizes == [3, 3, 1]
    assert count(cache) == 7
    assert_no_coverage(cache)


def test_portable_storage(cache):
    assert cache.path == (
        paths.installation_root()
        / "plugins"
        / "backtest"
        / "GoldenFib"
        / "data"
        / "aggtrades.sqlite"
    )

    assert paths.installation_root().name == (
        "renamed-portable-dex"
    )

    ingest(
        cache,
        FakeHTTP([trade(1), boundary(2)]),
    )

    assert count(cache) == 1
    assert_no_coverage(cache)


STRICT = replace(
    LIMITS,
    verify_start_boundary=True,
)


def test_start_boundary_enabled_by_default():
    assert r.RestLimits().verify_start_boundary is True


def test_verified_start_and_end_boundaries(cache):
    http = FakeHTTP(
        [
            trade(10, START),
            trade(11, END),
            boundary(12),
        ],
        [
            trade(9, START - 1),
        ],
    )

    result = ingest(
        cache, http, limits=STRICT
    )

    assert result.start_boundary_verified is True
    assert result.preceding_trade_id == 9
    assert result.preceding_timestamp_ms == START - 1
    assert result.boundary_trade_id == 12
    assert result.requests == 2
    assert result.pages == 1
    assert result.parsed_rows == 2
    assert count(cache) == 2

    assert http.requests[1]["params"] == {
        "symbol": SYMBOL,
        "limit": "1",
        "fromId": "9",
    }

    assert_no_coverage(cache)


@pytest.mark.parametrize(
    "predecessor,error",
    [
        (
            [],
            "REST_START_BOUNDARY_UNVERIFIED",
        ),
        (
            [trade(8, START - 1)],
            "REST_START_BOUNDARY_ID_MISMATCH",
        ),
        (
            [trade(9, START)],
            "REST_START_BOUNDARY_INCOMPLETE",
        ),
        (
            [trade(9, START + 1)],
            "REST_START_BOUNDARY_INCOMPLETE",
        ),
    ],
)
def test_invalid_start_boundary(
    cache, predecessor, error
):
    http = FakeHTTP(
        [trade(10), boundary(11)],
        predecessor,
    )

    with pytest.raises(
        r.AcquisitionError, match=error
    ):
        ingest(cache, http, limits=STRICT)

    assert count(cache) == 0
    assert_no_coverage(cache)


def test_first_aggregate_id_zero(cache):
    result = ingest(
        cache,
        FakeHTTP([
            trade(0),
            boundary(1),
        ]),
        limits=STRICT,
    )

    assert result.start_boundary_verified is True
    assert result.preceding_trade_id is None
    assert result.requests == 1
    assert count(cache) == 1
    assert_no_coverage(cache)


def test_verified_empty_interval(cache):
    result = ingest(
        cache,
        FakeHTTP(
            [boundary(10)],
            [trade(9, START - 1)],
        ),
        limits=STRICT,
    )

    assert result.start_boundary_verified is True
    assert result.parsed_rows == 0
    assert result.preceding_trade_id == 9
    assert result.boundary_trade_id == 10
    assert count(cache) == 0
    assert_no_coverage(cache)


def test_unverified_mode_explicit_evidence(cache):
    result = ingest(
        cache,
        FakeHTTP([
            trade(10),
            boundary(11),
        ]),
    )

    assert result.start_boundary_verified is False
    assert result.preceding_trade_id is None
    assert_no_coverage(cache)


def test_predecessor_request_consumes_budget(cache):
    http = FakeHTTP([
        trade(10),
        boundary(11),
    ])

    with pytest.raises(
        r.AcquisitionError,
        match="REST_REQUEST_BUDGET_EXHAUSTED",
    ):
        ingest(
            cache,
            http,
            limits=replace(
                STRICT,
                max_requests=1,
            ),
        )

    assert len(http.requests) == 1
    assert count(cache) == 0
    assert_no_coverage(cache)


def test_strict_boundary_multiple_pages(cache):
    result = ingest(
        cache,
        FakeHTTP(
            [trade(10), trade(11), trade(12)],
            [trade(9, START - 1)],
            [trade(13), boundary(14)],
        ),
        limits=STRICT,
    )

    assert result.start_boundary_verified is True
    assert result.pages == 2
    assert result.requests == 3
    assert result.parsed_rows == 4
    assert count(cache) == 4
    assert_no_coverage(cache)


def test_foreign_cache_path_rejected(cache, tmp_path):
    foreign = tmp_path / "foreign.sqlite"
    foreign.touch()

    fake_cache = Mock(path=foreign)
    http = Mock()

    with pytest.raises(
        (ValueError, RuntimeError, OSError)
    ):
        ingest(fake_cache, http)

    http.assert_not_called()
    fake_cache.insert_trades.assert_not_called()


def test_wrong_local_cache_path_rejected(cache):
    wrong = cache.path.parent / "wrong.sqlite"
    wrong.touch()

    fake_cache = Mock(path=wrong)
    http = Mock()

    with pytest.raises(
        r.AcquisitionError,
        match="INVALID_REST_CACHE_PATH",
    ):
        ingest(fake_cache, http)

    http.assert_not_called()


def test_hardlinked_cache_rejected(cache):
    import os

    link = cache.path.parent / "hardlink.sqlite"
    os.link(cache.path, link)

    http = Mock()

    with pytest.raises(
        r.AcquisitionError,
        match="UNSAFE_REST_CACHE_FILE",
    ):
        ingest(cache, http)

    http.assert_not_called()


def test_symlink_sidecar_rejected(cache, tmp_path):
    from pathlib import Path

    target = tmp_path / "foreign-journal"
    target.touch()

    sidecar = Path(
        str(cache.path) + "-journal"
    )

    assert not sidecar.exists()
    sidecar.symlink_to(target)

    http = Mock()

    with pytest.raises(
        (ValueError, RuntimeError, OSError)
    ):
        ingest(cache, http)

    http.assert_not_called()


def test_invalid_boundary_policy():
    with pytest.raises(
        ValueError,
        match="INVALID_BOUNDARY_POLICY",
    ):
        r.RestLimits(
            verify_start_boundary="false"
        )


def test_rest_result_fingerprint(cache):
    import sqlite3
    from contextlib import closing
    from plugins.backtest.acquisition import reconcile

    result = ingest(
        cache,
        FakeHTTP(
            [
                trade(10, START),
                trade(11, END),
                boundary(12),
            ],
            [
                trade(9, START - 1),
            ],
        ),
        limits=STRICT,
    )

    assert result.fingerprint.count == 2
    assert result.fingerprint.first_id == 10
    assert result.fingerprint.last_id == 11

    with closing(
        sqlite3.connect(str(cache.path))
    ) as conn:
        actual = reconcile.fingerprint_persisted(
            conn,
            result.market,
            result.symbol,
            result.start_ms,
            result.end_ms,
            batch_size=1,
        )

    reconcile.assert_reconciled(
        result.fingerprint,
        actual,
    )

    assert_no_coverage(cache)


def test_rest_empty_interval_fingerprint(cache):
    from plugins.backtest.acquisition import reconcile

    result = ingest(
        cache,
        FakeHTTP(
            [boundary(10)],
            [trade(9, START - 1)],
        ),
        limits=STRICT,
    )

    expected = reconcile.TradeDigest(
        result.market,
        result.symbol,
        result.start_ms,
        result.end_ms,
    ).result()

    assert result.start_boundary_verified
    assert result.fingerprint == expected
    assert result.fingerprint.count == 0

    assert_no_coverage(cache)


def test_rest_repeat_fingerprint(cache):
    def acquire():
        return ingest(
            cache,
            FakeHTTP(
                [trade(10), boundary(11)],
                [trade(9, START - 1)],
            ),
            limits=STRICT,
        )

    first = acquire()
    second = acquire()

    assert first.fingerprint == second.fingerprint
    assert second.inserted_rows == 0

    assert_no_coverage(cache)
