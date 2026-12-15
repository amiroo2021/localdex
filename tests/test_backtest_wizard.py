"""Portable backtest wizard interaction contracts."""
from datetime import datetime, timezone
from decimal import Decimal
from dataclasses import FrozenInstanceError

import pytest

from plugins.backtest import wizard as w


NOW = datetime(
    2026, 12, 15, 13, 46, 37,
    tzinfo=timezone.utc,
)

KEY = ("qualification", 1)


def timestamp(value):
    return int(value.timestamp() * 1000)


@pytest.fixture
def wizard(monkeypatch):
    monkeypatch.setattr(w, "_now_utc", lambda: NOW)
    monkeypatch.setattr(w, "_today_utc", lambda: NOW.date())

    monkeypatch.delenv(
        "GOLDENFIBO_BACKTEST_AGGRESSOR_SOURCE",
        raising=False,
    )

    def resolver(market, requested):
        if requested == "UNKNOWN":
            raise ValueError("Unknown instrument")

        symbol = requested.replace("/", "")

        if not symbol.endswith("USDT"):
            symbol += "USDT"

        return symbol, symbol, "95000.12"

    return w.BacktestWizard(
        instrument_resolver=resolver
    )


def cb(wizard, value, expected, key=KEY):
    screen = wizard.handle_callback(key, value)

    assert screen.state == expected, (
        value, expected, screen
    )

    return screen


def txt(wizard, value, expected, key=KEY):
    screen = wizard.handle_text(key, value)

    assert screen is not None

    assert screen.state == expected, (
        value, expected, screen
    )

    return screen


def binance(wizard, market="spot", side="both"):
    wizard.open(KEY)

    cb(wizard, "source:binance", "ladder")
    cb(wizard, f"ladder:{side}", "market")
    cb(wizard, f"market:{market}", "symbol")
    cb(wizard, "symbol:BTC", "confirm_instrument")
    cb(wizard, "confirm:instrument", "percentage")


def dukascopy(wizard, price_side="bid", side="both"):
    wizard.open(KEY)

    cb(wizard, "source:dukascopy", "ladder")
    cb(wizard, f"ladder:{side}", "dukascopy_symbol")
    cb(wizard, "dsymbol:xauusd", "dukascopy_side")
    cb(wizard, f"dside:{price_side}", "percentage")


def start_date(
    wizard, day="14", month=12, year="2026"
):
    txt(wizard, day, "month")
    cb(wizard, f"month:{month}", "await_year")
    txt(wizard, year, "end_date")


def ready(wizard):
    binance(wizard)
    cb(wizard, "pct:0.001", "await_day")
    start_date(wizard)
    cb(wizard, "end:today", "confirm_run")


def test_initial_screen(wizard):
    screen = wizard.open(KEY)

    assert screen.state == "source"

    callbacks = {
        button["callback_data"]
        for row in screen.buttons
        for button in row
    }

    assert callbacks == {
        "source:binance",
        "source:dukascopy",
        "exit",
    }


def test_provider_navigation(wizard):
    wizard.open(KEY)

    cb(wizard, "source:binance", "ladder")
    cb(wizard, "back:source", "source")
    cb(wizard, "source:dukascopy", "ladder")
    cb(wizard, "ladder:buy", "dukascopy_symbol")
    cb(wizard, "dsymbol:xauusd", "dukascopy_side")
    cb(wizard, "back:dukascopy_symbol", "dukascopy_symbol")


def test_custom_dukascopy_retry(wizard):
    wizard.open(KEY)

    cb(wizard, "source:dukascopy", "ladder")
    cb(wizard, "ladder:buy", "dukascopy_symbol")
    cb(wizard, "dsymbol:other", "await_dukascopy_symbol")

    txt(wizard, "../BAD", "await_dukascopy_symbol")
    txt(wizard, "XAU/USD", "dukascopy_side")

    assert wizard._states[KEY].symbol == "XAUUSD"


def test_custom_binance_retry(wizard):
    wizard.open(KEY)

    cb(wizard, "source:binance", "ladder")
    cb(wizard, "ladder:both", "market")
    cb(wizard, "market:spot", "symbol")
    cb(wizard, "symbol:other", "await_symbol")

    txt(wizard, "UNKNOWN", "await_symbol")
    txt(wizard, "ETH/USDT", "confirm_instrument")

    assert wizard._states[KEY].symbol == "ETHUSDT"


@pytest.mark.parametrize(
    "value",
    ["0.0001", "0.001", "0.01", "0.1", "1"],
)
def test_original_percentage_presets(wizard, value):
    binance(wizard)

    cb(wizard, f"pct:{value}", "await_day")

    actual = wizard._states[KEY].percentage

    assert isinstance(actual, Decimal)
    assert actual == Decimal(value)


@pytest.mark.parametrize(
    "value",
    [
        "NaN", "Infinity", "-Infinity",
        "-1", "0", "100", "1000",
        "invalid", "",
    ],
)
def test_invalid_percentage_retry(wizard, value):
    binance(wizard)

    cb(wizard, "pct:other", "await_percentage")
    txt(wizard, value, "await_percentage")

    assert wizard._states[KEY].percentage == Decimal(
        "0.001"
    )

    txt(wizard, "0.000123456789", "await_day")

    assert wizard._states[KEY].percentage == Decimal(
        "0.000123456789"
    )


def test_back_clears_text_expectation(wizard):
    binance(wizard)

    cb(wizard, "pct:other", "await_percentage")
    cb(wizard, "back:pct", "percentage")

    assert wizard._states[KEY].awaiting_text is None

    assert wizard.handle_text(
        KEY, "unexpected"
    ) is None


@pytest.mark.parametrize("market", ["spot", "futures"])
@pytest.mark.parametrize("side", ["buy", "sell", "both"])
def test_binance_today(wizard, market, side):
    binance(wizard, market, side)

    cb(wizard, "pct:0.001", "await_day")
    start_date(wizard)
    cb(wizard, "end:today", "confirm_run")

    request = wizard.build_request(KEY, now=NOW)

    assert request.provider == "binance"
    assert request.market == market
    assert request.side == side.upper()
    assert request.symbol == "BTCUSDT"
    assert request.percentage == Decimal("0.001")

    assert request.end_ms == timestamp(
        NOW.replace(second=0, microsecond=0)
    )


@pytest.mark.parametrize(
    "end_date,expected",
    [
        (
            "2026-12-14",
            datetime(
                2026, 12, 15,
                tzinfo=timezone.utc,
            ),
        ),
        (
            "2026-12-15",
            NOW.replace(second=0, microsecond=0),
        ),
    ],
)
def test_binance_custom_end(wizard, end_date, expected):
    binance(wizard)

    cb(wizard, "pct:0.001", "await_day")
    start_date(wizard)

    cb(wizard, "end:custom", "await_end_date")
    txt(wizard, end_date, "confirm_run")

    request = wizard.build_request(KEY, now=NOW)

    assert request.end_ms == timestamp(expected)


@pytest.mark.parametrize("price_side", ["bid", "ask"])
@pytest.mark.parametrize("mode", ["today", "custom"])
def test_dukascopy_closed_days(
    wizard, price_side, mode
):
    dukascopy(wizard, price_side)

    cb(wizard, "pct:0.001", "await_day")
    start_date(wizard)

    if mode == "today":
        cb(wizard, "end:today", "confirm_run")
    else:
        cb(wizard, "end:custom", "await_end_date")
        txt(wizard, "2026-12-15", "confirm_run")

    request = wizard.build_request(KEY, now=NOW)

    assert request.provider == "dukascopy"
    assert request.symbol == "XAUUSD"
    assert request.price_side == price_side
    assert request.side == "BOTH"

    assert request.end_ms == timestamp(
        NOW.replace(
            hour=0, minute=0,
            second=0, microsecond=0,
        )
    )


def test_invalid_day_retry(wizard):
    binance(wizard)

    cb(wizard, "pct:0.001", "await_day")

    for value in ("0", "32", "invalid"):
        txt(wizard, value, "await_day")

    txt(wizard, "14", "month")


def test_leap_year_validation(wizard):
    binance(wizard)

    cb(wizard, "pct:0.001", "await_day")
    txt(wizard, "29", "month")
    cb(wizard, "month:2", "await_year")

    txt(wizard, "2025", "await_year")
    txt(wizard, "2024", "end_date")

    cb(wizard, "end:custom", "await_end_date")
    txt(wizard, "2024-02-29", "confirm_run")

    request = wizard.build_request(KEY, now=NOW)

    assert request.end_ms - request.start_ms == 86400000


@pytest.mark.parametrize(
    "value",
    ["invalid", "2026-12-13", "2026-12-16"],
)
def test_invalid_end_date_retry(wizard, value):
    binance(wizard)

    cb(wizard, "pct:0.001", "await_day")
    start_date(wizard)

    cb(wizard, "end:custom", "await_end_date")
    txt(wizard, value, "await_end_date")
    txt(wizard, "2026-12-14", "confirm_run")


def test_frozen_single_consumption(wizard):
    ready(wizard)

    expected = wizard.build_request(KEY, now=NOW)

    cb(wizard, "run", "ready")
    cb(wizard, "run", "ready")

    actual = wizard.take_ready_request(KEY)

    assert actual == expected

    with pytest.raises(FrozenInstanceError):
        actual.symbol = "ETHUSDT"

    assert wizard.take_ready_request(KEY) is None

    cb(wizard, "run", "ready")

    assert wizard.take_ready_request(KEY) is None


def test_reopen_discards_request(wizard):
    ready(wizard)
    cb(wizard, "run", "ready")

    wizard.open(KEY)

    assert wizard.take_ready_request(KEY) is None


def test_exit_discards_request(wizard):
    ready(wizard)
    cb(wizard, "run", "ready")
    cb(wizard, "exit", "closed")

    assert KEY not in wizard._states
    assert KEY not in wizard._screens
    assert KEY not in wizard._ready_requests


def test_invalid_callback(wizard):
    screen = wizard.open(KEY)

    assert wizard.handle_callback(
        KEY, "run"
    ) == screen

    assert wizard.handle_callback(
        KEY, "market:futures"
    ) == screen


def test_session_isolation(wizard):
    other = ("qualification", 2)

    wizard.open(KEY)
    wizard.open(other)

    cb(wizard, "source:dukascopy", "ladder")

    assert wizard._states[KEY] is not wizard._states[other]

    assert wizard._screens[other].state == "source"

    wizard.reset(KEY)

    assert other in wizard._states


@pytest.mark.parametrize(
    "setting,expected",
    [
        ("candle", "candle"),
        ("aggtrade", "aggtrade"),
        (" AGGTRADE ", "aggtrade"),
        ("invalid", "candle"),
    ],
)
def test_aggressor_configuration(
    wizard, monkeypatch, setting, expected
):
    monkeypatch.setenv(
        "GOLDENFIBO_BACKTEST_AGGRESSOR_SOURCE",
        setting,
    )

    ready(wizard)

    assert wizard.build_request(
        KEY, now=NOW
    ).aggressor_source == expected


def test_dukascopy_disables_aggtrade(
    wizard, monkeypatch
):
    monkeypatch.setenv(
        "GOLDENFIBO_BACKTEST_AGGRESSOR_SOURCE",
        "aggtrade",
    )

    dukascopy(wizard)

    cb(wizard, "pct:0.001", "await_day")
    start_date(wizard)
    cb(wizard, "end:today", "confirm_run")

    assert wizard.build_request(
        KEY, now=NOW
    ).aggressor_source == "candle"


def test_no_completed_dukascopy_day(wizard):
    dukascopy(wizard)

    cb(wizard, "pct:0.001", "await_day")
    start_date(wizard, day="15")
    cb(wizard, "end:today", "confirm_run")

    with pytest.raises(ValueError):
        wizard.build_request(KEY, now=NOW)

    cb(wizard, "run", "error")

    assert wizard.take_ready_request(KEY) is None
