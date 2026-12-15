"""Offline qualification of portable historical providers."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import paths

from plugins.backtest import historical, service

from plugins.backtest.GoldenFib.goldenfibo.marketdata import (
    kline_cache,
    dukascopy_provider,
)


START = 1704067200000
END = START + 180000


def candles():
    return [
        [
            START + i * 60000,
            "100",
            "102",
            "99",
            "101",
            "10",
            START + i * 60000 + 59999,
            "1010",
            10,
            "4",
            "404",
            "0",
        ]
        for i in range(3)
    ]


@pytest.fixture
def portable_root(tmp_path, monkeypatch):
    root = tmp_path / "arbitrary-dex-installation"
    root.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: root
    )

    return root


@pytest.mark.parametrize(
    "market,base_url",
    [
        ("spot", "https://api.binance.com"),
        ("futures", "https://fapi.binance.com"),
    ],
)
def test_binance_provider_contract(
    portable_root, monkeypatch, market, base_url
):
    expected = candles()

    fetch = Mock(
        return_value=SimpleNamespace(klines=expected)
    )

    monkeypatch.setattr(
        kline_cache, "fetch_range_cached", fetch
    )

    progress = []

    result = historical.fetch_binance(
        " btcusdt ",
        market,
        START,
        END,
        on_progress=progress.append,
    )

    assert result == expected

    args, kwargs = fetch.call_args

    assert args == ("BTCUSDT", "1m", START, END)

    assert kwargs["market"] == market
    assert kwargs["base_url"] == base_url
    assert kwargs["refresh_tail_ms"] == 0
    assert kwargs["closed_only_before_ms"] == END
    assert kwargs["policy"] == kline_cache.CachePolicy.AUTO

    assert kwargs["cache"].path == (
        service.cache_path("binance")
    )

    assert progress[0]["stage"] == "download"

    assert not service.cache_path("aggtrade").exists()
    assert not service.cache_path("dukascopy").exists()


@pytest.mark.parametrize("market", ["spot", "futures"])
def test_real_binance_sqlite_cache_hit(
    portable_root, monkeypatch, market
):
    cache = service.open_binance_cache()

    cache.upsert_klines(
        "BTCUSDT",
        "1m",
        candles(),
        market=market,
    )

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected external HTTP request")

    monkeypatch.setattr(
        historical.urllib.request,
        "urlopen",
        forbidden,
    )

    result = historical.fetch_binance(
        "BTCUSDT",
        market,
        START,
        END,
    )

    assert len(result) == 3

    assert [int(row[0]) for row in result] == [
        START,
        START + 60000,
        START + 120000,
    ]

    assert float(result[0][4]) == 101.0

    assert not service.cache_path("aggtrade").exists()


def test_binance_market_cache_separation(portable_root):
    cache = service.open_binance_cache()

    cache.upsert_klines(
        "BTCUSDT",
        "1m",
        candles(),
        market="spot",
    )

    assert len(cache.read_range(
        "BTCUSDT", "1m", START, END, market="spot"
    )) == 3

    assert not cache.read_range(
        "BTCUSDT", "1m", START, END, market="futures"
    )


@pytest.mark.parametrize(
    "side,filename",
    [
        ("bid", "BID_candles_min_1.bi5"),
        ("ask", "ASK_candles_min_1.bi5"),
    ],
)
def test_dukascopy_url(side, filename):
    url = historical._dukascopy_artifact_url(
        "xauusd",
        date(2026, 1, 15),
        side,
    )

    assert url == (
        "https://datafeed.dukascopy.com/datafeed/"
        "XAUUSD/2026/00/15/" + filename
    )


def test_dukascopy_december_url():
    url = historical._dukascopy_artifact_url(
        "EURUSD",
        date(2026, 12, 31),
        "bid",
    )

    assert "/2026/11/31/" in url


def test_dukascopy_http_contract(monkeypatch):
    response = Mock()

    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = b"historical-artifact"

    urlopen = Mock(return_value=response)

    monkeypatch.setattr(
        historical.urllib.request,
        "urlopen",
        urlopen,
    )

    result = historical._fetch_dukascopy_artifact(
        "XAUUSD",
        date(2026, 1, 15),
        "ask",
    )

    assert result == b"historical-artifact"

    args, kwargs = urlopen.call_args

    assert args[0].full_url.endswith(
        "/ASK_candles_min_1.bi5"
    )

    assert kwargs["timeout"] == 30


@pytest.mark.parametrize("side", ["bid", "ask"])
def test_dukascopy_provider_contract(
    portable_root, monkeypatch, side
):
    expected = candles()

    provider = Mock()
    provider.fetch_range.return_value = expected

    factory = Mock(return_value=provider)

    monkeypatch.setattr(
        dukascopy_provider,
        "DukascopyProvider",
        factory,
    )

    progress = Mock()

    result = historical.fetch_dukascopy(
        " xauusd ",
        side,
        START,
        END,
        on_progress=progress,
    )

    assert result == expected

    args, kwargs = factory.call_args

    assert args[0].path == (
        service.cache_path("dukascopy")
    )

    assert kwargs["refresh_tail_days"] == 0

    assert kwargs["fetch_artifact"] is (
        historical._fetch_dukascopy_artifact
    )

    args, kwargs = provider.fetch_range.call_args

    from plugins.backtest.GoldenFib.goldenfibo.marketdata.historical import (
        HistoricalRequest,
    )

    assert args[0] == HistoricalRequest(
        "XAUUSD", START, END, side
    )

    assert kwargs["on_progress"] is progress

    assert not service.cache_path("binance").exists()
    assert not service.cache_path("aggtrade").exists()


@pytest.mark.parametrize(
    "start,end",
    [
        (-1, END),
        (START, START),
        (END, START),
        ("123", END),
        (START, 1.5),
        (True, END),
    ],
)
def test_invalid_interval(
    portable_root, start, end
):
    with pytest.raises(ValueError):
        historical.fetch_binance(
            "BTCUSDT", "spot", start, end
        )

    with pytest.raises(ValueError):
        historical.fetch_dukascopy(
            "XAUUSD", "bid", start, end
        )

    assert not paths.goldenfib_data_dir().exists()


def test_invalid_market(portable_root):
    with pytest.raises(ValueError):
        historical.fetch_binance(
            "BTCUSDT", "invalid", START, END
        )

    assert not paths.goldenfib_data_dir().exists()


def test_invalid_price_side(portable_root):
    with pytest.raises(ValueError):
        historical.fetch_dukascopy(
            "XAUUSD", "invalid", START, END
        )

    assert not paths.goldenfib_data_dir().exists()


def test_empty_symbols(portable_root):
    with pytest.raises(ValueError):
        historical.fetch_binance(
            " ", "spot", START, END
        )

    with pytest.raises(ValueError):
        historical.fetch_dukascopy(
            "", "bid", START, END
        )

    assert not paths.goldenfib_data_dir().exists()
