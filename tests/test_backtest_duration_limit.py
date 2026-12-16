from datetime import datetime, timezone
from decimal import Decimal

import pytest

from plugins.backtest import limits
from plugins.backtest.execution import (
    BacktestRequest,
    validate_request,
)
from plugins.backtest.web import parse_request


def ms(value):
    return int(
        datetime.fromisoformat(value)
        .replace(tzinfo=timezone.utc)
        .timestamp() * 1000
    )


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    monkeypatch.setattr(limits, "env_file", lambda: path)
    return path


def validate(start, end):
    return validate_request(
        BacktestRequest(
            provider="binance",
            symbol="SOLUSDT",
            side="BUY",
            percentage=Decimal("0.1"),
            market="futures",
            start_ms=ms(start),
            end_ms=ms(end),
        ),
        now_ms=ms("2030-01-01"),
    )


def test_default(config):
    assert limits.backtest_limit_years() == 2

    config.write_text("# No duration setting\n")
    assert limits.backtest_limit_years() == 2


def test_original_sol_request(config):
    result = validate(
        "2025-01-01",
        "2026-12-16T05:49",
    )
    assert limits.candle_budget(result) > 1_000_000
    assert limits.event_budget(result) > 1_500_000


@pytest.mark.parametrize("start,end", [
    ("2024-01-01", "2026-01-01"),
    ("2024-02-29", "2026-02-28"),
    ("2025-01-01", "2027-01-01"),
])
def test_exact_boundary(config, start, end):
    validate(start, end)


def test_excessive_duration(config):
    with pytest.raises(limits.BacktestLimitError) as exc:
        validate(
            "2024-01-01",
            "2026-01-01T00:01",
        )

    assert str(exc.value) == (
        "❌ Requested backtest duration exceeds "
        "the configured limit of 2 years. "
        "Select a shorter period or adjust "
        "BACKTEST_LIMIT_YEARS in .env."
    )


def test_three_year_override(config):
    config.write_text("BACKTEST_LIMIT_YEARS=3\n")
    validate("2024-01-01", "2027-01-01")


def test_one_year_override(config):
    config.write_text("BACKTEST_LIMIT_YEARS=1\n")
    with pytest.raises(
        limits.BacktestLimitError,
        match="configured limit of 1 year",
    ):
        validate("2025-01-01", "2026-01-02")


@pytest.mark.parametrize("value", [
    "", "0", "-1", "abc", "1.5",
])
def test_invalid_setting(config, value):
    config.write_text(
        f"BACKTEST_LIMIT_YEARS={value}\n"
    )

    with pytest.raises(limits.BacktestLimitError):
        limits.backtest_limit_years()


def test_webtrade(config):
    form = {
        "csrf": "test",
        "provider": "binance",
        "market": "futures",
        "price_side": "bid",
        "symbol": "SOLUSDT",
        "side": "BUY",
        "percentage": "0.1",
        "start_date": "2025-01-01",
        "end_date": "",
        "aggressor_source": "candle",
    }

    now = datetime(
        2026, 12, 16, 5, 49,
        tzinfo=timezone.utc,
    )

    result = parse_request(form, now=now)
    assert limits.candle_budget(result) > 1_000_000

    form["start_date"] = "2023-01-01"

    with pytest.raises(
        limits.BacktestLimitError,
        match="configured limit of 2 years",
    ):
        parse_request(form, now=now)
