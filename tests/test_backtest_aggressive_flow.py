"""Portable aggressive-flow regression tests."""

from contextlib import contextmanager, closing
from types import SimpleNamespace
import sqlite3
from unittest.mock import Mock

import pytest

from plugins.backtest import aggressive_flow as flow
from plugins.backtest.acquisition import coverage


T0 = 1700000040000
T1 = T0 + 60_000
T2 = T1 + 60_000


def candle(ts, volume, quote, buy_base, buy_quote):
    return [
        ts,
        "100", "110", "90", "100",
        str(volume),
        ts + 59_999,
        str(quote),
        10,
        str(buy_base),
        str(buy_quote),
        "0",
    ]


def state():
    return SimpleNamespace(
        symbol="BTCUSDT",
        legs=[
            SimpleNamespace(step=0, ts_ms=T0),
            SimpleNamespace(step=1, ts_ms=T1),
        ],
    )


def candles():
    return [
        candle(T0, 10, 1000, 6, 600),
        candle(T1, 20, 2200, 8, 880),
    ]


def test_candle_ladder_math():
    result = flow.calculate_aggressive_flow(
        candles(), state()
    )

    ladder = result["ladder"]

    assert result["status"] == "COMPLETE"
    assert result["source"] == "candle"

    assert ladder["buy_base"] == 14
    assert ladder["sell_base"] == 16
    assert ladder["total_base"] == 30

    assert ladder["buy_vwap"] == pytest.approx(
        1480 / 14
    )
    assert ladder["sell_vwap"] == pytest.approx(
        1720 / 16
    )

    assert ladder["delta"] == -2
    assert ladder["delta_ratio"] == pytest.approx(
        -2 / 30
    )


def test_active_step_math():
    result = flow.calculate_aggressive_flow(
        candles(), state()
    )

    step = result["step"]

    assert step["buy_base"] == 8
    assert step["sell_base"] == 12
    assert step["buy_vwap"] == pytest.approx(110)
    assert step["sell_vwap"] == pytest.approx(110)
    assert step["delta"] == -4


def test_per_step_boundaries():
    result = flow.calculate_aggressive_flow(
        candles(), state()
    )

    rows = result["per_step"]

    assert set(rows) == {0, 1}

    assert rows[0]["buy_base"] == 6
    assert rows[0]["sell_base"] == 4
    assert rows[0]["is_active"] is False

    assert rows[1]["buy_base"] == 8
    assert rows[1]["sell_base"] == 12
    assert rows[1]["ladder_buy_base"] == 14
    assert rows[1]["ladder_sell_base"] == 16
    assert rows[1]["is_active"] is True


def test_old_closed_cycle_excluded():
    s = SimpleNamespace(
        symbol="BTCUSDT",
        legs=[
            SimpleNamespace(step=0, ts_ms=T1),
        ],
    )

    result = flow.calculate_aggressive_flow(
        candles(), s
    )

    assert result["ladder"]["buy_base"] == 8
    assert result["ladder"]["sell_base"] == 12


def test_dukascopy_unavailable(monkeypatch):
    opener = Mock(
        side_effect=AssertionError("Cache opened")
    )

    monkeypatch.setattr(
        flow.service, "open_aggtrade_cache", opener
    )

    result = flow.calculate_aggressive_flow(
        candles(),
        state(),
        provider="dukascopy",
        source="aggtrade",
    )

    assert result["status"] == (
        flow.UNAVAILABLE_DUKASCOPY
    )
    assert result["ladder"]["buy_vwap"] is None
    assert result["step"]["sell_vwap"] is None
    assert result["per_step"] == {}

    opener.assert_not_called()


def test_incomplete_aggtrade_never_aggregates(monkeypatch):
    cache = Mock()
    conn = object()

    @contextmanager
    def snapshot(candidate):
        assert candidate is cache
        yield conn

    monkeypatch.setattr(
        coverage, "analytics_snapshot", snapshot
    )

    check = Mock(return_value=False)

    monkeypatch.setattr(
        coverage, "coverage_covers_on_connection", check
    )

    result = flow.calculate_aggressive_flow(
        candles(), state(),
        source="aggtrade", cache=cache,
    )

    assert result["status"] == flow.INCOMPLETE_AGGTRADE_COVERAGE
    assert result["coverage"]["covered"] is False
    assert result["ladder"]["buy_vwap"] is None
    assert result["per_step"] == {}

    check.assert_called_once_with(
        conn, "spot", "BTCUSDT", T0, T2 - 1
    )

    cache.coverage_covers.assert_not_called()
    cache.aggregate_aggressive_metrics.assert_not_called()
    cache.aggregate_aggressive_metrics_on_connection.assert_not_called()
    cache.query_trades_range.assert_not_called()
    cache.ensure_coverage.assert_not_called()


def test_complete_aggtrade_uses_sql_only(monkeypatch):
    cache = Mock()
    conn = object()

    @contextmanager
    def snapshot(candidate):
        assert candidate is cache
        yield conn

    monkeypatch.setattr(
        coverage, "analytics_snapshot", snapshot
    )

    check = Mock(return_value=True)

    monkeypatch.setattr(
        coverage, "coverage_covers_on_connection", check
    )

    cache.aggregate_aggressive_metrics_on_connection.return_value = {
        "status": "COMPLETE",
        "trade_count": 10,
        "buy_qty": 6,
        "sell_qty": 4,
        "total_qty": 10,
        "buy_vwap": 101,
        "sell_vwap": 99,
        "delta": 2,
        "delta_ratio": 0.2,
    }

    result = flow.calculate_aggressive_flow(
        candles(), state(),
        source="aggtrade",
        market="futures",
        cache=cache,
    )

    assert result["status"] == "COMPLETE"
    assert result["coverage"]["covered"] is True
    assert result["ladder"]["buy_vwap"] == 101
    assert result["step"]["sell_vwap"] == 99

    check.assert_called_once_with(
        conn, "futures", "BTCUSDT", T0, T2 - 1
    )

    calls = (
        cache.aggregate_aggressive_metrics_on_connection
        .call_args_list
    )

    assert len(calls) == 3

    assert all(call.args[0] is conn for call in calls)

    assert {tuple(call.args[1:]) for call in calls} == {
        ("futures", "BTCUSDT", T0, T2 - 1),
        ("futures", "BTCUSDT", T1, T2 - 1),
        ("futures", "BTCUSDT", T0, T1 - 1),
    }

    cache.coverage_covers.assert_not_called()
    cache.aggregate_aggressive_metrics.assert_not_called()
    cache.query_trades_range.assert_not_called()
    cache.ensure_coverage.assert_not_called()


def test_empty_state():
    result = flow.calculate_aggressive_flow(
        candles(),
        SimpleNamespace(legs=[]),
    )

    assert result["status"] == "EMPTY"
    assert result["per_step"] == {}


def test_missing_taker_fields():
    result = flow.calculate_aggressive_flow(
        [[T0, 100, 110, 90, 100, 10]],
        state(),
    )

    assert result["status"] == "EMPTY"
    assert result["ladder"]["buy_vwap"] is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"provider": "unknown"},
        {"source": "unknown"},
        {"market": "unknown"},
    ],
)
def test_invalid_modes(kwargs):
    with pytest.raises(ValueError):
        flow.calculate_aggressive_flow(
            candles(), state(), **kwargs
        )


@pytest.fixture
def real_aggtrade_cache(tmp_path, monkeypatch):
    import paths

    root = tmp_path / "arbitrary-portable-dex"
    root.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: root
    )

    cache = flow.service.open_aggtrade_cache()

    assert cache.path == (
        root / "plugins" / "backtest" / "GoldenFib"
        / "data" / "aggtrades.sqlite"
    )

    return cache


def seed_sqlite_trades(cache):
    """Populate synthetic trades directly in the real schema."""
    import sqlite3

    with sqlite3.connect(cache.path) as conn:
        columns = {
            row[1]
            for row in conn.execute(
                "PRAGMA table_info(agg_trades)"
            )
        }

        required = {
            "market",
            "symbol",
            "timestamp_ms",
            "price",
            "quantity",
            "buyer_is_maker",
            "first_trade_id",
            "last_trade_id",
            "id_domain",
        }

        assert required <= columns, columns

        trades = [
            (T0 - 1, 900, 100, 0),
            (T0, 100, 2, 0),
            (T0 + 1, 90, 1, 1),
            (T1, 110, 3, 0),
            (T2 - 1, 120, 4, 1),
            (T2, 999, 100, 0),
        ]

        for i, (ts, price, qty, maker) in enumerate(
            trades, start=1
        ):
            values = {
                "market": "spot",
                "symbol": "BTCUSDT",
                "timestamp_ms": ts,
                "price": str(price),
                "quantity": str(qty),
                "buyer_is_maker": maker,
                "first_trade_id": i,
                "last_trade_id": i,
                "id_domain": "aggtrade",
                "agg_trade_id": i,
                "trade_id": i,
                "agg_id": i,
                "source": "test",
            }

            values = {
                k: v for k, v in values.items()
                if k in columns
            }

            names = ", ".join(values)
            placeholders = ", ".join(
                "?" for _ in values
            )

            conn.execute(
                f"INSERT INTO agg_trades ({names}) "
                f"VALUES ({placeholders})",
                tuple(values.values()),
            )


def seed_verified_interval(
    cache, start=T0, end=T2 - 1,
    market="spot", symbol="BTCUSDT",
    version=None,
):
    coverage.initialize_ledger(cache)

    if version is None:
        version = coverage.VERIFICATION_VERSION

    with closing(sqlite3.connect(cache.path)) as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO portable_verified_coverage (
                    market, symbol, start_ms, end_ms,
                    source, verification_version,
                    verified_at_ms, evidence_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    market, symbol, start, end,
                    "rest", version, T2,
                    '{"fixture":true}',
                ),
            )


def test_real_sqlite_aggressive_flow(
    real_aggtrade_cache, monkeypatch
):
    cache = real_aggtrade_cache

    seed_sqlite_trades(cache)

    seed_verified_interval(cache)

    assert coverage.coverage_covers(
        cache, "spot", "BTCUSDT", T0, T2 - 1
    )

    def forbidden(*args, **kwargs):
        pytest.fail(
            "Unexpected trade materialization or download"
        )

    monkeypatch.setattr(
        cache, "query_trades_range", forbidden
    )

    monkeypatch.setattr(
        cache, "ensure_coverage", forbidden
    )

    result = flow.calculate_aggressive_flow(
        candles(),
        state(),
        source="aggtrade",
        cache=cache,
    )

    assert result["status"] == "COMPLETE"
    assert result["coverage"]["covered"] is True

    ladder = result["ladder"]

    assert ladder["trade_count"] == 4
    assert ladder["buy_base"] == 5
    assert ladder["sell_base"] == 5
    assert ladder["buy_vwap"] == pytest.approx(106)
    assert ladder["sell_vwap"] == pytest.approx(114)
    assert ladder["delta"] == pytest.approx(0)

    step = result["step"]

    assert step["trade_count"] == 2
    assert step["buy_base"] == 3
    assert step["sell_base"] == 4
    assert step["buy_vwap"] == pytest.approx(110)
    assert step["sell_vwap"] == pytest.approx(120)
    assert step["delta"] == pytest.approx(-1)
    assert step["delta_ratio"] == pytest.approx(-1 / 7)

    rows = result["per_step"]

    assert rows[0]["buy_vwap"] == pytest.approx(100)
    assert rows[0]["sell_vwap"] == pytest.approx(90)
    assert rows[0]["is_active"] is False

    assert rows[1]["ladder_buy_vwap"] == pytest.approx(106)
    assert rows[1]["ladder_sell_vwap"] == pytest.approx(114)
    assert rows[1]["is_active"] is True


def test_real_sqlite_partial_coverage(
    real_aggtrade_cache
):
    cache = real_aggtrade_cache

    seed_sqlite_trades(cache)

    seed_verified_interval(cache, T0, T1 - 1)

    result = flow.calculate_aggressive_flow(
        candles(),
        state(),
        source="aggtrade",
        cache=cache,
    )

    assert result["status"] == (
        flow.INCOMPLETE_AGGTRADE_COVERAGE
    )

    assert result["coverage"]["covered"] is False
    assert result["ladder"]["buy_vwap"] is None
    assert result["step"]["sell_vwap"] is None
    assert result["per_step"] == {}


def test_real_sqlite_market_separation(
    real_aggtrade_cache
):
    cache = real_aggtrade_cache

    seed_sqlite_trades(cache)

    seed_verified_interval(cache)

    result = flow.calculate_aggressive_flow(
        candles(),
        state(),
        source="aggtrade",
        market="futures",
        cache=cache,
    )

    assert result["status"] == (
        flow.INCOMPLETE_AGGTRADE_COVERAGE
    )


def test_real_sqlite_symbol_separation(
    real_aggtrade_cache
):
    cache = real_aggtrade_cache

    seed_sqlite_trades(cache)

    seed_verified_interval(cache)

    result = flow.calculate_aggressive_flow(
        candles(),
        state(),
        source="aggtrade",
        symbol="ETHUSDT",
        cache=cache,
    )

    assert result["status"] == (
        flow.INCOMPLETE_AGGTRADE_COVERAGE
    )


def calculate_exact(cache, **kwargs):
    return flow.calculate_aggressive_flow(
        candles(), state(),
        source="aggtrade",
        cache=cache,
        **kwargs,
    )


def test_legacy_coverage_rejected(real_aggtrade_cache):
    cache = real_aggtrade_cache
    seed_sqlite_trades(cache)

    cache.record_coverage(
        "spot", "BTCUSDT", T0, T2 - 1,
        source="legacy",
    )

    assert cache.coverage_covers(
        "spot", "BTCUSDT", T0, T2 - 1
    )

    result = calculate_exact(cache)

    assert result["status"] == flow.INCOMPLETE_AGGTRADE_COVERAGE
    assert result["coverage"]["covered"] is False


def test_wrong_verification_version_rejected(real_aggtrade_cache):
    cache = real_aggtrade_cache
    seed_sqlite_trades(cache)

    seed_verified_interval(
        cache, version=coverage.VERIFICATION_VERSION + 1
    )

    assert calculate_exact(cache)["status"] == (
        flow.INCOMPLETE_AGGTRADE_COVERAGE
    )


def test_adjacent_certified_intervals(real_aggtrade_cache):
    cache = real_aggtrade_cache
    seed_sqlite_trades(cache)

    seed_verified_interval(cache, T0, T1 - 1)
    seed_verified_interval(cache, T1, T2 - 1)

    result = calculate_exact(cache)

    assert result["coverage"]["covered"] is True
    assert result["ladder"]["trade_count"] == 4


def test_one_millisecond_gap_rejected(real_aggtrade_cache):
    cache = real_aggtrade_cache
    seed_sqlite_trades(cache)

    seed_verified_interval(cache, T0, T1 - 2)
    seed_verified_interval(cache, T1, T2 - 1)

    assert calculate_exact(cache)["status"] == (
        flow.INCOMPLETE_AGGTRADE_COVERAGE
    )


def test_read_snapshot_rejects_writes(real_aggtrade_cache):
    cache = real_aggtrade_cache
    seed_sqlite_trades(cache)
    seed_verified_interval(cache)

    with coverage.analytics_snapshot(cache) as conn:
        assert conn.in_transaction
        assert conn.execute(
            "PRAGMA query_only"
        ).fetchone()[0] == 1

        with pytest.raises(sqlite3.OperationalError):
            conn.execute(
                "DELETE FROM agg_trades"
            )

    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_snapshot_connection_closed_on_exception(
    real_aggtrade_cache
):
    cache = real_aggtrade_cache

    with pytest.raises(RuntimeError, match="synthetic"):
        with coverage.analytics_snapshot(cache) as conn:
            raise RuntimeError("synthetic")

    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_shared_sql_matches_legacy_api(real_aggtrade_cache):
    cache = real_aggtrade_cache
    seed_sqlite_trades(cache)

    windows = [
        (T0, T2 - 1),
        (T0, T1 - 1),
        (T1, T2 - 1),
        (T0, T0),
        (T0 + 2, T1 - 1),
        (T1, T0),
    ]

    expected = [
        cache.aggregate_aggressive_metrics(
            "spot", "BTCUSDT", start, end
        )
        for start, end in windows
    ]

    with coverage.analytics_snapshot(cache) as conn:
        actual = [
            cache.aggregate_aggressive_metrics_on_connection(
                conn, "spot", "BTCUSDT", start, end
            )
            for start, end in windows
        ]

        assert conn.in_transaction

    assert actual == expected


def test_certified_empty_interval(real_aggtrade_cache):
    cache = real_aggtrade_cache
    seed_verified_interval(cache)

    result = calculate_exact(cache)

    assert result["coverage"]["covered"] is True
    assert result["ladder"]["trade_count"] == 0
    assert result["ladder"]["buy_vwap"] is None
    assert result["ladder"]["sell_vwap"] is None


def test_uninitialized_ledger_not_created_by_analytics(
    real_aggtrade_cache
):
    cache = real_aggtrade_cache

    assert calculate_exact(cache)["coverage"]["covered"] is False

    with closing(sqlite3.connect(cache.path)) as conn:
        assert conn.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type='table'
              AND name='portable_verified_coverage'
            """
        ).fetchone() is None


def test_snapshot_survives_concurrent_trade_mutation(
    real_aggtrade_cache, monkeypatch
):
    cache = real_aggtrade_cache
    seed_sqlite_trades(cache)
    seed_verified_interval(cache)

    original = cache.aggregate_aggressive_metrics_on_connection
    connections = []
    mutated = False

    def aggregate(conn, market, symbol, start, end):
        nonlocal mutated

        connections.append(conn)

        if not mutated:
            # Coverage was already read in the analytics
            # transaction. Commit a write using a different
            # connection before the first metric query.
            with closing(
                sqlite3.connect(cache.path, timeout=2)
            ) as writer:
                with writer:
                    cursor = writer.execute(
                        """
                        UPDATE agg_trades
                        SET price='999'
                        WHERE market='spot'
                          AND symbol='BTCUSDT'
                          AND timestamp_ms=?
                        """,
                        (T0,),
                    )

                    assert cursor.rowcount == 1

            mutated = True

            # The writer invalidated the current ledger,
            # while the original reader retains its snapshot.
            assert not coverage.coverage_covers(
                cache, "spot", "BTCUSDT", T0, T2 - 1
            )

        return original(
            conn, market, symbol, start, end
        )

    monkeypatch.setattr(
        cache,
        "aggregate_aggressive_metrics_on_connection",
        aggregate,
    )

    result = calculate_exact(cache)

    assert mutated
    assert result["coverage"]["covered"] is True

    # Every metric must reflect the original database state.
    assert result["ladder"]["buy_vwap"] == pytest.approx(106)
    assert result["per_step"][0]["buy_vwap"] == pytest.approx(100)
    assert result["per_step"][1]["ladder_buy_vwap"] == pytest.approx(106)

    assert len(connections) == 3
    assert all(c is connections[0] for c in connections)

    # A new calculation must reject the invalidated coverage.
    subsequent = calculate_exact(cache)

    assert subsequent["status"] == flow.INCOMPLETE_AGGTRADE_COVERAGE
    assert subsequent["coverage"]["covered"] is False
    assert len(connections) == 3


def test_unordered_leg_timestamps_rejected(real_aggtrade_cache):
    s = state()
    s.legs.reverse()

    with pytest.raises(
        ValueError, match="INVALID_AGGTRADE_LEG_TIMESTAMPS"
    ):
        flow.calculate_aggressive_flow(
            candles(), s,
            source="aggtrade",
            cache=real_aggtrade_cache,
        )


def test_future_leg_timestamp_rejected(real_aggtrade_cache):
    s = state()
    s.legs[-1].ts_ms = T2

    with pytest.raises(
        ValueError, match="INVALID_AGGTRADE_LEG_TIMESTAMPS"
    ):
        flow.calculate_aggressive_flow(
            candles(), s,
            source="aggtrade",
            cache=real_aggtrade_cache,
        )


def test_equal_leg_timestamps_supported(real_aggtrade_cache):
    cache = real_aggtrade_cache
    seed_sqlite_trades(cache)
    seed_verified_interval(cache)

    s = state()
    s.legs[1].ts_ms = T0

    result = flow.calculate_aggressive_flow(
        candles(), s,
        source="aggtrade",
        cache=cache,
    )

    assert result["coverage"]["covered"] is True
    assert result["per_step"][0]["trade_count"] == 0
    assert result["per_step"][1]["trade_count"] == 4


def test_candle_mode_never_opens_snapshot(monkeypatch):
    forbidden = Mock(
        side_effect=AssertionError("Unexpected SQLite snapshot")
    )

    monkeypatch.setattr(
        coverage, "analytics_snapshot", forbidden
    )

    result = flow.calculate_aggressive_flow(
        candles(), state(), source="candle"
    )

    assert result["status"] == "COMPLETE"
    assert result["ladder"]["buy_base"] == 14
    forbidden.assert_not_called()


def test_dukascopy_never_opens_snapshot(monkeypatch):
    forbidden = Mock(
        side_effect=AssertionError("Unexpected SQLite snapshot")
    )

    monkeypatch.setattr(
        coverage, "analytics_snapshot", forbidden
    )

    result = flow.calculate_aggressive_flow(
        candles(), state(),
        provider="dukascopy",
        source="aggtrade",
    )

    assert result["status"] == flow.UNAVAILABLE_DUKASCOPY
    forbidden.assert_not_called()
