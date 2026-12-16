from decimal import Decimal
from types import SimpleNamespace

import pytest

from plugins.backtest.replay_display import replay_display
from plugins.backtest.telegram_delivery import progress_text
from plugins.backtest.web_results import progress_content


@pytest.mark.parametrize(
    "phase,unit,label",
    [
        ("download", "candles", "Downloading historical data"),
        ("download", "days", "Downloading historical data"),
        ("loading", "candles", "Loading historical data"),
    ],
)
def test_historical_progress_both_frontends(phase, unit, label):
    snap = SimpleNamespace(
        stage="historical",
        status="RUNNING",
        elapsed_seconds=20,
        job_id="a" * 32,
        progress={
            "phase": phase,
            "unit": unit,
            "done": 250,
            "total": 1000,
            "rate": 25.0,
            "eta_seconds": 30,
        },
    )

    request = SimpleNamespace(
        provider="binance",
        market="futures",
        symbol="SOLUSDT",
        side="BUY",
        percentage=Decimal("0.1"),
    )

    telegram = progress_text(request, snap)
    web = progress_content(snap, "test-csrf")

    for output in (telegram, web):
        assert label in output
        assert "25.0%" in output
        assert f"{unit.capitalize()}: 250 / 1,000" in output
        assert "Stage ETA: 30s" in output

    assert "█" in telegram
    assert "<progress" in web


@pytest.mark.parametrize(
    "done,total",
    [(0, 0), (None, None), (1001, 1000), (-1, 1000)],
)
def test_unknown_or_invalid_totals(done, total):
    snap = SimpleNamespace(
        stage="historical",
        status="RUNNING",
        progress={
            "phase": "loading",
            "done": done,
            "total": total,
        },
    )

    assert replay_display(snap)[1] is None


def test_binance_batched_read_parity(tmp_path):
    from plugins.backtest.GoldenFib.goldenfibo.marketdata.kline_cache import (
        KlineCache,
    )

    cache = KlineCache(tmp_path / "test.sqlite")

    rows = [
        [
            i * 60000, "100", "101", "99", "100",
            "10", i * 60000 + 59999, "1000",
            10, "5", "500", "0",
        ]
        for i in range(20000)
    ]

    cache.upsert_klines("SOLUSDT", "1m", rows)

    expected = cache.read_range(
        "SOLUSDT", "1m", 0, 20000 * 60000
    )

    progress = []

    actual = cache.read_range(
        "SOLUSDT", "1m", 0, 20000 * 60000,
        on_progress=progress.append,
    )

    assert actual == expected
    assert progress[0]["done"] == 0
    assert progress[-1]["done"] == 20000
    assert progress[-1]["total"] == 20000
    assert all(p["total"] == 20000 for p in progress)


def test_actual_binance_download_progress(tmp_path):
    from urllib.parse import urlparse, parse_qs

    from plugins.backtest.GoldenFib.goldenfibo.marketdata.kline_cache import (
        KlineCache,
        fetch_range_cached,
    )

    cache = KlineCache(tmp_path / "download.sqlite")
    start = 1735689600000
    count = 2500
    end = start + count * 60000

    rows = [
        [
            start + i * 60000,
            "100", "101", "99", "100",
            "10", start + i * 60000 + 59999,
            "1000", 10, "5", "500", "0",
        ]
        for i in range(count)
    ]

    cache.upsert_klines(
        "SOLUSDT", "1m", rows[:500]
    )

    requests = []

    def fetch(url):
        query = parse_qs(urlparse(url).query)
        a = int(query["startTime"][0])
        b = int(query["endTime"][0])
        limit = int(query["limit"][0])

        requests.append((a, b))

        return [
            row for row in rows
            if a <= row[0] <= b
        ][:limit]

    updates = []

    result = fetch_range_cached(
        "SOLUSDT",
        "1m",
        start,
        end,
        cache=cache,
        refresh_tail_ms=0,
        closed_only_before_ms=end,
        fetch=fetch,
        on_progress=updates.append,
        sleep_s=0,
    )

    assert len(result.klines) == count
    assert result.klines == rows

    download = [
        p for p in updates
        if p.get("stage") == "downloading_gaps"
    ]

    assert download[0]["download_done"] == 0
    assert download[-1]["download_done"] == 2000
    assert all(
        p["download_total"] == 2000
        for p in download
    )

    loading = [
        p for p in updates
        if p.get("phase") == "loading"
    ]

    assert loading[-1]["done"] == count
    assert loading[-1]["total"] == count

    assert requests

    # Fully cached repeat must not download again.
    requests.clear()
    updates.clear()

    cached = fetch_range_cached(
        "SOLUSDT",
        "1m",
        start,
        end,
        cache=cache,
        refresh_tail_ms=0,
        closed_only_before_ms=end,
        fetch=fetch,
        on_progress=updates.append,
        sleep_s=0,
    )

    assert cached.klines == result.klines
    assert not requests

    assert not any(
        p.get("stage") == "downloading_gaps"
        for p in updates
    )
