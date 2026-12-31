import pytest

from plugins.trade.agents import x_bulk_agent as B


@pytest.mark.parametrize(
    "oi,expected",
    [
        ("2", "200"),
        ("0", "0"),
        ("invalid", None),
    ],
)
def test_bulk_liquidity(monkeypatch, oi, expected):
    monkeypatch.setattr(
        B, "_find_market",
        lambda *args: {"symbol": "BTC-USD"},
    )

    monkeypatch.setattr(
        B, "_ticker",
        lambda *args: {
            "symbol": "BTC-USD",
            "markPrice": "100",
            "openInterest": oi,
            "quoteVolume": "5000",
        },
    )

    monkeypatch.setattr(
        B, "_price_from_ticker",
        lambda *args: "100",
    )

    result = B._market_price(
        {}, "account", {"symbol": "BTC-USD"},
    )

    assert result.success

    fields = result.market_price.to_dict()

    assert fields["open_interest_usd"] == expected
    assert fields["volume_24h_usd"] == "5000"


def test_bulk_wrong_ticker_identity(monkeypatch):
    monkeypatch.setattr(
        B, "_find_market",
        lambda *args: {"symbol": "BTC-USD"},
    )

    monkeypatch.setattr(
        B, "_ticker",
        lambda *args: {
            "symbol": "ETH-USD",
            "markPrice": "100",
            "openInterest": "10",
            "quoteVolume": "5000",
        },
    )

    monkeypatch.setattr(
        B, "_price_from_ticker",
        lambda *args: "100",
    )

    result = B._market_price(
        {}, "account", {"symbol": "BTC-USD"},
    )

    fields = result.market_price.to_dict()

    assert fields["open_interest_usd"] is None
    assert fields["volume_24h_usd"] is None
