"""Offline qualification of bounded archive ingestion."""

import hashlib
import io
import zipfile

from dataclasses import replace
from unittest.mock import Mock

import pytest

import paths

from plugins.backtest import service
from plugins.backtest.acquisition import archive as a


DAY = "2025-01-01"
START = 1735689600000
END = START + 86400000 - 1
SYMBOL = "BTCUSDT"
FILENAME = f"{SYMBOL}-aggTrades-{DAY}.csv"

HEADER = (
    "agg_trade_id,price,quantity,"
    "first_trade_id,last_trade_id,"
    "transact_time,is_buyer_maker\n"
)

LIMITS = a.ArchiveLimits(
    buffer_bytes=64,
    batch_size=2,
    min_free_bytes=0,
    max_zip_bytes=1024 * 1024,
    max_csv_bytes=1024 * 1024,
)


def row(
    agg_id=1,
    ts=START,
    price="100",
    qty="2",
    maker="false",
):
    return (
        f"{agg_id},{price},{qty},"
        f"{agg_id},{agg_id},{ts},{maker}\n"
    )


def valid_rows():
    return (
        row(1, START, "100", "2", "false")
        + row(2, START + 1, "90", "1", "true")
        + row(3, START + 2, "110", "3", "false")
        + row(4, END, "120", "4", "true")
    )


def zip_payload(text, filename=FILENAME):
    output = io.BytesIO()

    with zipfile.ZipFile(
        output,
        "w",
        compression=zipfile.ZIP_DEFLATED,
    ) as z:
        z.writestr(filename, text)

    return output.getvalue()


class FakeHTTP:
    def __init__(self, payload, checksum=None):
        self.payload = payload
        self.checksum = (
            checksum
            if checksum is not None
            else hashlib.sha256(payload).hexdigest()
        )
        self.requests = []

    def __call__(self, request, *, timeout):
        url = request.full_url
        self.requests.append(url)

        assert url.startswith(
            "https://data.binance.vision/"
        )

        if url.endswith(".CHECKSUM"):
            name = url.rsplit("/", 1)[-1]
            name = name.removesuffix(".CHECKSUM")

            return io.BytesIO(
                f"{self.checksum}  {name}\n".encode()
            )

        return io.BytesIO(self.payload)


@pytest.fixture
def cache(tmp_path, monkeypatch):
    root = tmp_path / "arbitrary-dex-installation"
    root.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: root,
    )

    return service.open_aggtrade_cache()


def ingest(cache, text=None, **kwargs):
    if text is None:
        text = valid_rows()

    kwargs.setdefault(
        "opener",
        FakeHTTP(zip_payload(text)),
    )

    kwargs.setdefault("limits", LIMITS)

    market = kwargs.pop("market", "spot")

    return a.ingest_archive_day(
        cache,
        market,
        SYMBOL,
        DAY,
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


def assert_clean_downloads():
    directory = (
        paths.goldenfib_data_dir() / "downloads"
    )

    if directory.exists():
        assert list(directory.iterdir()) == []


def test_spot_archive_real_sqlite(cache):
    result = ingest(cache)

    assert result.market == "spot"
    assert result.symbol == SYMBOL
    assert result.start_ms == START
    assert result.end_ms == END
    assert result.parsed_rows == 4
    assert result.inserted_rows == 4
    assert len(result.sha256) == 64
    assert count(cache) == 4

    metrics = cache.aggregate_aggressive_metrics(
        "spot", SYMBOL, START, END
    )

    assert metrics["buy_qty"] == pytest.approx(5)
    assert metrics["sell_qty"] == pytest.approx(5)
    assert metrics["buy_vwap"] == pytest.approx(106)
    assert metrics["sell_vwap"] == pytest.approx(114)

    assert_no_coverage(cache)
    assert_clean_downloads()


def test_futures_archive_with_header(cache):
    result = ingest(
        cache,
        HEADER + valid_rows(),
        market="futures",
    )

    assert result.parsed_rows == 4
    assert count(cache, "futures") == 4
    assert count(cache, "spot") == 0

    assert_no_coverage(cache, "futures")


def test_microsecond_timestamp_normalization(cache):
    text = (
        row(1, START * 1000 + 999)
        + row(2, END * 1000 + 999)
    )

    result = ingest(cache, text)

    assert result.parsed_rows == 2

    trades = cache.query_trades_range(
        "spot", SYMBOL, START, END
    )

    assert [t.ts_ms for t in trades] == [
        START, END
    ]


def test_repeated_ingestion_is_idempotent(cache):
    first = ingest(cache)
    second = ingest(cache)

    assert first.inserted_rows == 4
    assert second.parsed_rows == 4
    assert second.inserted_rows == 0
    assert count(cache) == 4

    assert_no_coverage(cache)


def test_checksum_mismatch(cache):
    opener = FakeHTTP(
        zip_payload(valid_rows()),
        checksum="0" * 64,
    )

    with pytest.raises(
        a.AcquisitionError,
        match="ARCHIVE_CHECKSUM_MISMATCH",
    ):
        ingest(cache, opener=opener)

    assert count(cache) == 0
    assert_no_coverage(cache)
    assert_clean_downloads()


def test_corrupt_zip(cache):
    opener = FakeHTTP(b"not a zip archive")

    with pytest.raises(zipfile.BadZipFile):
        ingest(cache, opener=opener)

    assert count(cache) == 0
    assert_no_coverage(cache)
    assert_clean_downloads()


def test_unexpected_filename(cache):
    opener = FakeHTTP(
        zip_payload(valid_rows(), "wrong.csv")
    )

    with pytest.raises(
        a.AcquisitionError,
        match="UNEXPECTED_ARCHIVE_FILENAME",
    ):
        ingest(cache, opener=opener)

    assert count(cache) == 0
    assert_clean_downloads()


@pytest.mark.parametrize(
    "text,error",
    [
        (
            row(maker="unknown"),
            "INVALID_MAKER_SIDE",
        ),
        (
            row(maker=""),
            "INVALID_MAKER_SIDE",
        ),
        (
            row(price="NaN"),
            "INVALID_ARCHIVE_TRADE",
        ),
        (
            row(price="inf"),
            "INVALID_ARCHIVE_TRADE",
        ),
        (
            row(price="0"),
            "INVALID_ARCHIVE_TRADE",
        ),
        (
            row(qty="-1"),
            "INVALID_ARCHIVE_TRADE",
        ),
        (
            row(ts=START - 1),
            "ARCHIVE_TIMESTAMP_OUTSIDE_DAY",
        ),
        (
            row(ts=END + 1),
            "ARCHIVE_TIMESTAMP_OUTSIDE_DAY",
        ),
        (
            "1,100,2\n",
            "INVALID_ARCHIVE_COLUMN_COUNT",
        ),
        (
            row(price="invalid"),
            "INVALID_ARCHIVE_NUMERIC_FIELD",
        ),
        (
            row(2) + row(1),
            "ARCHIVE_ID_ORDER_ERROR",
        ),
        (
            row(1, START + 1) + row(2, START),
            "ARCHIVE_TIME_ORDER_ERROR",
        ),
        (
            HEADER,
            "EMPTY_ARCHIVE",
        ),
    ],
)
def test_invalid_archive_rows(cache, text, error):
    with pytest.raises(
        a.AcquisitionError,
        match=error,
    ):
        ingest(cache, text)

    assert_no_coverage(cache)
    assert_clean_downloads()


@pytest.mark.parametrize(
    "limits,error",
    [
        (
            replace(LIMITS, max_zip_bytes=10),
            "COMPRESSED_ARCHIVE_LIMIT",
        ),
        (
            replace(LIMITS, max_csv_bytes=10),
            "DECOMPRESSED_ARCHIVE_LIMIT",
        ),
        (
            replace(LIMITS, max_line_bytes=10),
            "ARCHIVE_LINE_LIMIT",
        ),
    ],
)
def test_size_limits(cache, limits, error):
    with pytest.raises(
        a.AcquisitionError,
        match=error,
    ):
        ingest(cache, limits=limits)

    assert count(cache) == 0
    assert_no_coverage(cache)
    assert_clean_downloads()


def test_disk_reserve(cache, monkeypatch):
    monkeypatch.setattr(
        a.shutil,
        "disk_usage",
        lambda path: Mock(free=0),
    )

    opener = Mock(
        side_effect=AssertionError(
            "Unexpected HTTP request"
        )
    )

    with pytest.raises(
        a.AcquisitionError,
        match="INSUFFICIENT_DISK_SPACE",
    ):
        ingest(
            cache,
            limits=replace(
                LIMITS, min_free_bytes=1
            ),
            opener=opener,
        )

    opener.assert_not_called()
    assert count(cache) == 0


def test_cancel_before_download(cache):
    opener = Mock(
        side_effect=AssertionError(
            "Unexpected HTTP request"
        )
    )

    with pytest.raises(a.AcquisitionCancelled):
        ingest(
            cache,
            cancelled=lambda: True,
            opener=opener,
        )

    opener.assert_not_called()
    assert count(cache) == 0


def test_cancel_during_download(cache):
    opener = FakeHTTP(
        zip_payload(valid_rows())
    )

    def cancelled():
        return len(opener.requests) >= 2

    with pytest.raises(a.AcquisitionCancelled):
        ingest(
            cache,
            opener=opener,
            cancelled=cancelled,
        )

    assert count(cache) == 0
    assert_no_coverage(cache)
    assert_clean_downloads()


def test_cancel_after_first_batch_and_resume(cache):
    progress = []

    with pytest.raises(a.AcquisitionCancelled):
        ingest(
            cache,
            on_progress=progress.append,
            cancelled=lambda: bool(progress),
        )

    assert count(cache) == 2
    assert_no_coverage(cache)
    assert_clean_downloads()

    result = ingest(cache)

    assert result.parsed_rows == 4
    assert result.inserted_rows == 2
    assert count(cache) == 4
    assert_no_coverage(cache)


def test_malformed_later_row_never_marks_coverage(cache):
    text = (
        row(1)
        + row(2, START + 1)
        + row(3, START + 2, maker="unknown")
    )

    with pytest.raises(
        a.AcquisitionError,
        match="INVALID_MAKER_SIDE",
    ):
        ingest(cache, text)

    assert count(cache) == 2
    assert_no_coverage(cache)
    assert_clean_downloads()


def test_batches_are_bounded(cache, monkeypatch):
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

    text = "".join(
        row(i + 1, START + i)
        for i in range(101)
    )

    result = ingest(cache, text)

    assert result.parsed_rows == 101
    assert result.inserted_rows == 101
    assert sum(sizes) == 101
    assert max(sizes) <= LIMITS.batch_size
    assert len(sizes) == 51

    assert_no_coverage(cache)


def test_invalid_market():
    with pytest.raises(ValueError):
        a.archive_url(
            "unknown", SYMBOL, DAY
        )


def test_invalid_symbol():
    with pytest.raises(ValueError):
        a.archive_url(
            "spot", "../BTCUSDT", DAY
        )


def test_future_archive_rejected():
    with pytest.raises(ValueError):
        a.archive_url(
            "spot", SYMBOL, "2099-01-01"
        )


def test_portable_storage(cache):
    root = paths.installation_root()

    assert root.name == (
        "arbitrary-dex-installation"
    )

    assert cache.path == (
        root
        / "plugins"
        / "backtest"
        / "GoldenFib"
        / "data"
        / "aggtrades.sqlite"
    )

    ingest(cache)

    assert_clean_downloads()


@pytest.mark.parametrize(
    "changed",
    [
        row(1, START, "101", "2", "false"),
        row(1, START, "100", "3", "false"),
        row(1, START + 1, "100", "2", "false"),
        row(1, START, "100", "2", "true"),
    ],
)
def test_conflicting_existing_trade(cache, changed):
    ingest(cache, row(1))

    with pytest.raises(
        a.AcquisitionError,
        match="CONFLICTING_ARCHIVE_TRADE",
    ):
        ingest(cache, changed)

    assert count(cache) == 1
    assert_no_coverage(cache)
    assert_clean_downloads()


def test_multiple_zip_members_rejected(cache):
    output = io.BytesIO()

    with zipfile.ZipFile(output, "w") as z:
        z.writestr(FILENAME, valid_rows())
        z.writestr("extra.csv", valid_rows())

    with pytest.raises(
        a.AcquisitionError,
        match="UNEXPECTED_ARCHIVE_MEMBERS",
    ):
        ingest(
            cache,
            opener=FakeHTTP(output.getvalue()),
        )

    assert count(cache) == 0
    assert_no_coverage(cache)
    assert_clean_downloads()


def test_oversized_zip_directory_rejected(cache):
    import struct

    payload = bytearray(zip_payload(valid_rows()))

    offset = payload.rfind(b"PK\x05\x06")

    assert offset >= 0

    struct.pack_into(
        "<I", payload, offset + 12, 65537
    )

    with pytest.raises(
        a.AcquisitionError,
        match="ZIP_DIRECTORY_LIMIT",
    ):
        ingest(
            cache,
            opener=FakeHTTP(bytes(payload)),
        )

    assert count(cache) == 0
    assert_no_coverage(cache)
    assert_clean_downloads()


def test_missing_persisted_trade_rejected(
    cache, monkeypatch
):
    monkeypatch.setattr(
        cache,
        "insert_trades",
        lambda *args, **kwargs: 0,
    )

    with pytest.raises(
        a.AcquisitionError,
        match="ARCHIVE_TRADE_NOT_PERSISTED",
    ):
        ingest(cache)

    assert count(cache) == 0
    assert_no_coverage(cache)


def test_archive_result_fingerprint(cache):
    import sqlite3
    from contextlib import closing
    from plugins.backtest.acquisition import reconcile

    result = ingest(cache)

    assert result.fingerprint.count == result.parsed_rows
    assert result.fingerprint.count > 0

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


def test_archive_repeat_fingerprint(cache):
    first = ingest(cache)
    second = ingest(cache)

    assert first.fingerprint == second.fingerprint
    assert second.inserted_rows == 0

    assert_no_coverage(cache)
