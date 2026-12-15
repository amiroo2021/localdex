"""Public Binance instrument resolver contracts."""
import io
import json

import pytest

from plugins.backtest.instruments import (
    InstrumentResolutionError,
    resolve_binance_instrument,
)


DIRECTORY = {
    "symbols": [
        {
            "symbol": "BTCUSDT",
            "baseAsset": "BTC",
            "quoteAsset": "USDT",
            "status": "TRADING",
        },
        {
            "symbol": "ETHUSDT",
            "baseAsset": "ETH",
            "quoteAsset": "USDT",
            "status": "TRADING",
        },
        {
            "symbol": "ETHBTC",
            "baseAsset": "ETH",
            "quoteAsset": "BTC",
            "status": "TRADING",
        },
    ]
}


def response(payload):
    return io.BytesIO(
        json.dumps(payload).encode()
    )


class FakeHTTP:
    def __init__(
        self, directory=None, ticker=None
    ):
        self.directory = (
            DIRECTORY if directory is None else directory
        )

        self.ticker = (
            {
                "symbol": "BTCUSDT",
                "price": "95000.12",
            }
            if ticker is None else ticker
        )

        self.calls = []

    def __call__(self, request, *, timeout):
        self.calls.append(request.full_url)

        assert request.get_method() == "GET"
        assert timeout == 10.0

        assert not request.has_header("Authorization")

        if "exchangeInfo" in request.full_url:
            payload = self.directory
        else:
            payload = self.ticker

        if isinstance(payload, Exception):
            raise payload

        return response(payload)


@pytest.mark.parametrize("market", ["spot", "futures"])
@pytest.mark.parametrize(
    "requested",
    ["BTC", "btc", "BTCUSDT", "BTC/USDT", " BTC "],
)
def test_resolution(market, requested):
    http = FakeHTTP()

    result = resolve_binance_instrument(
        market, requested, opener=http
    )

    assert result == (
        "BTCUSDT", "BTC/USDT", "95000.12"
    )

    assert len(http.calls) == 2

    if market == "spot":
        assert http.calls[0].startswith(
            "https://api.binance.com/api/v3/"
        )
    else:
        assert http.calls[0].startswith(
            "https://fapi.binance.com/fapi/v1/"
        )


def test_explicit_non_usdt_pair():
    http = FakeHTTP(
        ticker={
            "symbol": "ETHBTC",
            "price": "0.035",
        }
    )

    assert resolve_binance_instrument(
        "spot", "ETH/BTC", opener=http
    ) == ("ETHBTC", "ETH/BTC", "0.035")


@pytest.mark.parametrize(
    "market,requested",
    [
        ("invalid", "BTC"),
        ("spot", ""),
        ("spot", "../BTC"),
        ("spot", "BTC?symbol=ETH"),
        ("spot", "BTC//USDT"),
        ("spot", "A" * 41),
        ("spot", None),
    ],
)
def test_invalid_before_http(market, requested):
    http = FakeHTTP()

    with pytest.raises(InstrumentResolutionError):
        resolve_binance_instrument(
            market, requested, opener=http
        )

    assert not http.calls


def test_unknown_instrument():
    http = FakeHTTP()

    with pytest.raises(InstrumentResolutionError):
        resolve_binance_instrument(
            "spot", "UNKNOWN", opener=http
        )

    assert len(http.calls) == 1


@pytest.mark.parametrize(
    "directory",
    [
        {},
        {"symbols": "invalid"},
        {"symbols": []},
        {"code": -1000},
        {
            "symbols": [
                DIRECTORY["symbols"][0],
                DIRECTORY["symbols"][0],
            ]
        },
    ],
)
def test_invalid_directory(directory):
    http = FakeHTTP(directory=directory)

    with pytest.raises(InstrumentResolutionError):
        resolve_binance_instrument(
            "spot", "BTC", opener=http
        )


@pytest.mark.parametrize(
    "ticker",
    [
        TimeoutError("Synthetic timeout"),
        {"symbol": "ETHUSDT", "price": "1"},
        {"symbol": "BTCUSDT", "price": "NaN"},
        {"symbol": "BTCUSDT", "price": "Infinity"},
        {"symbol": "BTCUSDT", "price": "0"},
        {"symbol": "BTCUSDT", "price": "-1"},
        {"symbol": "BTCUSDT"},
        {"code": -1000},
    ],
)
def test_optional_price_failure(ticker):
    http = FakeHTTP(ticker=ticker)

    assert resolve_binance_instrument(
        "spot", "BTC", opener=http
    ) == ("BTCUSDT", "BTC/USDT", "?")


def test_directory_timeout():
    http = FakeHTTP(
        directory=TimeoutError("Synthetic timeout")
    )

    with pytest.raises(InstrumentResolutionError):
        resolve_binance_instrument(
            "spot", "BTC", opener=http
        )
