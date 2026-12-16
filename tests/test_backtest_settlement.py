from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from plugins.backtest.wizard import BacktestWizard


NOW = datetime(
    2026, 12, 15, 13, 18, 37,
    tzinfo=timezone.utc,
)

KEY = (123, 456)


@pytest.mark.parametrize(
    "mode,source,provider,expected",
    [
        ("today", "aggtrade", "binance",
         NOW.replace(second=0) - timedelta(minutes=1)),
        ("custom", "aggtrade", "binance",
         NOW.replace(second=0) - timedelta(minutes=1)),
        ("today", "candle", "binance",
         NOW.replace(second=0)),
        ("custom", "candle", "binance",
         NOW.replace(second=0)),
        ("historical", "aggtrade", "binance",
         NOW.replace(hour=0, minute=0, second=0)),
        ("today", "aggtrade", "dukascopy",
         NOW.replace(hour=0, minute=0, second=0)),
        ("custom", "aggtrade", "dukascopy",
         NOW.replace(hour=0, minute=0, second=0)),
    ],
)
def test_settlement_boundary(
    monkeypatch, mode, source, provider, expected
):
    monkeypatch.setenv(
        "GOLDENFIBO_BACKTEST_AGGRESSOR_SOURCE",
        source,
    )

    start = NOW.date() - timedelta(days=1)

    state = SimpleNamespace(
        year=start.year,
        month=start.month,
        day=start.day,
        end_mode="custom" if mode == "historical" else mode,
        end_date=start if mode == "historical" else NOW.date(),
        data_source=provider,
        symbol="BTCUSDT" if provider == "binance" else "EURUSD",
        ladder="BUY",
        percentage="0.001",
        market="spot",
        price_side="bid",
    )

    # Exercise the real request builder without UI navigation.
    wizard = SimpleNamespace(_states={KEY: state})

    request = BacktestWizard.build_request(
        wizard, KEY, now=NOW
    )

    assert request.end_ms == int(
        expected.timestamp() * 1000
    )

    assert request.aggressor_source == (
        "candle" if provider == "dukascopy" else source
    )
