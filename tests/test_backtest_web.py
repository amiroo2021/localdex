from datetime import datetime, timezone
from decimal import Decimal

import pytest

from plugins.backtest.web import (
    FORM_FIELDS,
    form_content,
    parse_request,
)


NOW = datetime(
    2026, 12, 15, 13, 25, 42,
    tzinfo=timezone.utc,
)


def form(**changes):
    values = {
        "csrf": "synthetic",
        "provider": "binance",
        "market": "futures",
        "price_side": "bid",
        "symbol": "BTCUSDT",
        "side": "BOTH",
        "percentage": "0.001",
        "start_date": "2025-01-01",
        "end_date": "2025-01-01",
        "aggressor_source": "candle",
    }

    values.update(changes)
    return values


def ms(year, month, day, hour=0, minute=0):
    return int(datetime(
        year, month, day, hour, minute,
        tzinfo=timezone.utc,
    ).timestamp() * 1000)


def test_standard_request():
    request = parse_request(form(), now=NOW)

    assert request.symbol == "BTCUSDT"
    assert request.side == "BOTH"
    assert request.market == "futures"
    assert request.percentage == Decimal("0.001")
    assert request.start_ms == ms(2025, 1, 1)
    assert request.end_ms == ms(2025, 1, 2)


@pytest.mark.parametrize("market", ["spot", "futures"])
@pytest.mark.parametrize("side", ["BUY", "SELL", "BOTH"])
@pytest.mark.parametrize("percentage", [
    "0.0001", "0.001", "0.01", "0.1", "1",
])
def test_original_options(market, side, percentage):
    request = parse_request(form(
        market=market,
        side=side,
        percentage=percentage,
    ), now=NOW)

    assert request.market == market
    assert request.side == side
    assert request.percentage == Decimal(percentage)


def test_today_candle():
    request = parse_request(form(
        start_date="2026-12-14",
        end_date="",
    ), now=NOW)

    assert request.end_ms == ms(
        2026, 12, 15, 13, 25
    )


def test_today_aggtrade_settlement():
    request = parse_request(form(
        start_date="2026-12-14",
        end_date="",
        aggressor_source="aggtrade",
    ), now=NOW)

    assert request.end_ms == ms(
        2026, 12, 15, 13, 24
    )


def test_explicit_today_is_capped():
    request = parse_request(form(
        start_date="2026-12-14",
        end_date="2026-12-15",
    ), now=NOW)

    assert request.end_ms == ms(
        2026, 12, 15, 13, 25
    )


@pytest.mark.parametrize("price_side", ["bid", "ask"])
def test_dukascopy(price_side):
    request = parse_request(form(
        provider="dukascopy",
        symbol="XAUUSD",
        price_side=price_side,
        start_date="2026-12-14",
        end_date="",
        aggressor_source="aggtrade",
    ), now=NOW)

    assert request.provider == "dukascopy"
    assert request.market == "spot"
    assert request.price_side == price_side
    assert request.aggressor_source == "candle"
    assert request.end_ms == ms(2026, 12, 15)


def test_binance_pair_normalization():
    request = parse_request(form(
        symbol=" btc/usdt ",
    ), now=NOW)

    assert request.symbol == "BTCUSDT"


def test_custom_percentage():
    request = parse_request(form(
        percentage="0.0035",
    ), now=NOW)

    assert request.percentage == Decimal("0.0035")


@pytest.mark.parametrize("changes", [
    {"provider": "other"},
    {"market": "other"},
    {"price_side": "other"},
    {"side": "other"},
    {"aggressor_source": "other"},
    {"symbol": "../.env"},
    {"symbol": "<script>"},
    {"symbol": ""},
    {"symbol": "X" * 41},
    {"percentage": "0"},
    {"percentage": "-1"},
    {"percentage": "100"},
    {"percentage": "NaN"},
    {"percentage": "Infinity"},
    {"percentage": "1e999999"},
    {"percentage": ""},
    {"start_date": ""},
    {"start_date": "2025-02-30"},
    {"start_date": "2025-1-1"},
    {"end_date": "2024-12-31"},
    {"end_date": "2027-01-01"},
    {"start_date": "2020-01-01"},
    {"provider": "dukascopy",
     "start_date": "2026-12-15",
     "end_date": ""},
])
def test_invalid_requests(changes):
    with pytest.raises(ValueError):
        parse_request(form(**changes), now=NOW)


def test_missing_field():
    values = form()
    del values["symbol"]

    with pytest.raises(ValueError):
        parse_request(values, now=NOW)


def test_unexpected_field():
    with pytest.raises(ValueError):
        parse_request(form(extra="x"), now=NOW)


def test_form_fields():
    body = form_content("synthetic")

    for field in FORM_FIELDS:
        assert f'name="{field}"' in body

    assert 'action="/backtest/start"' in body
    assert "GoldenFib Backtest" in body
    assert "Run Backtest" in body


def test_form_escaping():
    body = form_content(
        '"><script>',
        values={"symbol": '"><script>'},
        error="<script>alert(1)</script>",
    )

    assert "<script>" not in body
    assert "&lt;script&gt;" in body


def test_form_preserves_selection():
    body = form_content(
        "synthetic",
        values={
            "provider": "dukascopy",
            "symbol": "XAUUSD",
            "percentage": "0.01",
        },
    )

    assert 'value="dukascopy" selected' in body
    assert 'value="XAUUSD"' in body
    assert 'value="0.01"' in body
