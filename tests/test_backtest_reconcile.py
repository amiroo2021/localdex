"""Offline qualification of normalized trade reconciliation."""

import sqlite3

from contextlib import closing
from dataclasses import replace

import pytest

import paths

from plugins.backtest import service
from plugins.backtest.acquisition import reconcile as r
from plugins.backtest.acquisition.archive import (
    AcquisitionError,
    AcquisitionCancelled,
)


MARKET = "spot"
SYMBOL = "BTCUSDT"
START = 1735689600000
END = START + 999


@pytest.fixture
def cache(tmp_path, monkeypatch):
    root = tmp_path / "arbitrary-dex"
    root.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: root,
    )

    return service.open_aggtrade_cache()


def new_digest(
    market=MARKET,
    symbol=SYMBOL,
    start=START,
    end=END,
):
    return r.TradeDigest(
        market, symbol, start, end
    )


def trade_row(
    agg_id=1,
    price="100.00",
    qty="2.00",
    timestamp=None,
    maker=0,
    domain="aggtrade",
):
    if timestamp is None:
        timestamp = START

    return (
        agg_id,
        price,
        qty,
        agg_id,
        agg_id,
        timestamp,
        maker,
        domain,
    )


def seed(
    cache,
    *rows,
    market=MARKET,
    symbol=SYMBOL,
):
    with closing(
        sqlite3.connect(str(cache.path))
    ) as conn:
        with conn:
            conn.executemany(
                """
                INSERT INTO agg_trades (
                    market,
                    symbol,
                    agg_trade_id,
                    price,
                    quantity,
                    first_trade_id,
                    last_trade_id,
                    timestamp_ms,
                    buyer_is_maker,
                    id_domain
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                [
                    (market, symbol, *row)
                    for row in rows
                ],
            )


def expected(*rows):
    digest = new_digest()

    for row in rows:
        digest.add(*row)

    return digest.result()


def persisted(cache, **kwargs):
    with closing(
        sqlite3.connect(str(cache.path))
    ) as conn:
        return r.fingerprint_persisted(
            conn,
            MARKET,
            SYMBOL,
            START,
            END,
            **kwargs,
        )


def test_empty_fingerprint(cache):
    result = persisted(cache)

    assert result.count == 0
    assert result.first_id is None
    assert result.last_id is None

    r.assert_reconciled(
        expected(), result
    )


def test_normalized_values():
    a = expected(
        trade_row(price="100.00", qty="2.0")
    )

    b = expected(
        trade_row(price=100.0, qty=2.0)
    )

    assert a == b


def test_real_sqlite_reconciliation(cache):
    rows = [
        trade_row(1),
        trade_row(2, timestamp=START + 1),
        trade_row(3, timestamp=END, maker=1),
    ]

    seed(cache, *rows)

    actual = persisted(cache)

    assert actual.count == 3
    assert actual.first_id == 1
    assert actual.last_id == 3

    r.assert_reconciled(
        expected(*rows),
        actual,
    )


def test_additional_trade_rejected(cache):
    first = trade_row(1)
    extra = trade_row(2)

    seed(cache, first, extra)

    with pytest.raises(
        AcquisitionError,
        match="RECONCILIATION_COUNT_MISMATCH",
    ):
        r.assert_reconciled(
            expected(first),
            persisted(cache),
        )


def test_missing_trade_rejected(cache):
    first = trade_row(1)
    second = trade_row(2)

    seed(cache, first)

    with pytest.raises(
        AcquisitionError,
        match="RECONCILIATION_COUNT_MISMATCH",
    ):
        r.assert_reconciled(
            expected(first, second),
            persisted(cache),
        )


@pytest.mark.parametrize(
    "changed",
    [
        trade_row(price="101"),
        trade_row(qty="3"),
        trade_row(timestamp=START + 1),
        trade_row(maker=1),
        trade_row(agg_id=2),
        (1, "100", "2", 0, 1, START, 0, "aggtrade"),
        (1, "100", "2", 1, 2, START, 0, "aggtrade"),
    ],
)
def test_modified_trade_rejected(cache, changed):
    seed(cache, changed)

    with pytest.raises(
        AcquisitionError,
        match="RECONCILIATION_FINGERPRINT_MISMATCH",
    ):
        r.assert_reconciled(
            expected(trade_row()),
            persisted(cache),
        )


def test_raw_trade_domain_rejected(cache):
    seed(
        cache,
        trade_row(domain="raw"),
    )

    with pytest.raises(
        AcquisitionError,
        match="UNEXPECTED_TRADE_DOMAIN",
    ):
        persisted(cache)


def test_market_isolation(cache):
    row = trade_row()

    seed(cache, row)
    seed(cache, row, market="futures")

    r.assert_reconciled(
        expected(row),
        persisted(cache),
    )


def test_symbol_isolation(cache):
    row = trade_row()

    seed(cache, row)
    seed(cache, row, symbol="ETHUSDT")

    r.assert_reconciled(
        expected(row),
        persisted(cache),
    )


def test_interval_isolation(cache):
    row = trade_row(2)

    seed(
        cache,
        trade_row(1, timestamp=START - 1),
        row,
        trade_row(3, timestamp=END + 1),
    )

    r.assert_reconciled(
        expected(row),
        persisted(cache),
    )


def test_identity_bound_fingerprint():
    base = new_digest().result()

    alternatives = [
        new_digest(market="futures").result(),
        new_digest(symbol="ETHUSDT").result(),
        new_digest(start=START + 1).result(),
        new_digest(end=END + 1).result(),
    ]

    assert all(
        item.sha256 != base.sha256
        for item in alternatives
    )


@pytest.mark.parametrize(
    "size",
    [1, 2, 7, 100, 2000],
)
def test_batch_independence(cache, size):
    rows = [
        trade_row(
            i,
            timestamp=START + i,
            maker=i % 2,
        )
        for i in range(1, 102)
    ]

    seed(cache, *rows)

    r.assert_reconciled(
        expected(*rows),
        persisted(cache, batch_size=size),
    )


@pytest.mark.parametrize(
    "size",
    [0, -1, 10001, True],
)
def test_invalid_batch_size(cache, size):
    with pytest.raises(
        ValueError,
        match="INVALID_RECONCILIATION_BATCH_SIZE",
    ):
        persisted(cache, batch_size=size)


@pytest.mark.parametrize(
    "value",
    ["NaN", "inf", "0", "-1", "invalid", True],
)
def test_invalid_price(value):
    with pytest.raises(
        AcquisitionError,
        match="INVALID_FINGERPRINT_NUMBER",
    ):
        expected(trade_row(price=value))


def test_duplicate_id_rejected():
    with pytest.raises(
        AcquisitionError,
        match="FINGERPRINT_ID_ORDER_ERROR",
    ):
        expected(
            trade_row(1),
            trade_row(1),
        )


def test_reversed_timestamp_rejected():
    with pytest.raises(
        AcquisitionError,
        match="FINGERPRINT_TIME_ORDER_ERROR",
    ):
        expected(
            trade_row(1, timestamp=START + 1),
            trade_row(2, timestamp=START),
        )


def test_outside_interval_rejected():
    with pytest.raises(
        AcquisitionError,
        match="FINGERPRINT_TIMESTAMP_OUTSIDE_RANGE",
    ):
        expected(
            trade_row(timestamp=END + 1)
        )


def test_unknown_maker_side_rejected():
    with pytest.raises(
        AcquisitionError,
        match="INVALID_FINGERPRINT_MAKER_SIDE",
    ):
        expected(trade_row(maker=2))


def test_cancel_before_read(cache):
    with pytest.raises(AcquisitionCancelled):
        persisted(
            cache,
            cancelled=lambda: True,
        )


def test_cancel_during_read(cache):
    seed(
        cache,
        *[
            trade_row(i)
            for i in range(1, 10)
        ],
    )

    calls = 0

    def cancelled():
        nonlocal calls
        calls += 1
        return calls >= 4

    with pytest.raises(AcquisitionCancelled):
        persisted(
            cache,
            batch_size=1,
            cancelled=cancelled,
        )


def test_invalid_fingerprint_version():
    valid = expected()

    invalid = replace(
        valid,
        version=999,
    )

    with pytest.raises(
        AcquisitionError,
        match="INVALID_TRADE_FINGERPRINT",
    ):
        r.assert_reconciled(
            valid, invalid
        )


def test_invalid_fingerprint_hash():
    valid = expected()

    invalid = replace(
        valid,
        sha256="invalid",
    )

    with pytest.raises(
        AcquisitionError,
        match="INVALID_TRADE_FINGERPRINT",
    ):
        r.assert_reconciled(
            valid, invalid
        )


def test_reconciliation_does_not_certify(cache):
    row = trade_row()

    seed(cache, row)

    r.assert_reconciled(
        expected(row),
        persisted(cache),
    )

    assert not r.coverage.coverage_covers(
        cache,
        MARKET,
        SYMBOL,
        START,
        END,
    )
