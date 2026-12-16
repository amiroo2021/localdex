"""Portable historical backtest duration policy."""

from calendar import monthrange
from datetime import datetime, timezone

from dotenv import dotenv_values
from paths import env_file


DEFAULT_BACKTEST_LIMIT_YEARS = 2


class BacktestLimitError(ValueError):
    """User-facing historical duration error."""


def backtest_limit_years():
    path = env_file()
    values = (
        dotenv_values(path, interpolate=False)
        if path.is_file() else {}
    )

    raw = values.get(
        "BACKTEST_LIMIT_YEARS",
        str(DEFAULT_BACKTEST_LIMIT_YEARS),
    )

    try:
        years = int(raw)
        if not 1 <= years <= 9998:
            raise ValueError
    except (ValueError, TypeError):
        raise BacktestLimitError(
            "❌ Invalid BACKTEST_LIMIT_YEARS in .env. "
            "Enter a positive whole number of years."
        ) from None

    return years


def validate_duration(start_ms, end_ms):
    years = backtest_limit_years()

    start = datetime.fromtimestamp(
        start_ms / 1000, tz=timezone.utc
    )
    end = datetime.fromtimestamp(
        end_ms / 1000, tz=timezone.utc
    )

    year = start.year + years

    if year > 9999:
        return

    deadline = start.replace(
        year=year,
        day=min(
            start.day,
            monthrange(year, start.month)[1],
        ),
    )

    if end > deadline:
        unit = "year" if years == 1 else "years"
        raise BacktestLimitError(
            "❌ Requested backtest duration exceeds "
            f"the configured limit of {years} {unit}. "
            "Select a shorter period or adjust "
            "BACKTEST_LIMIT_YEARS in .env."
        )


def candle_budget(request):
    return (request.end_ms - request.start_ms) // 60_000


def event_budget(request):
    return max(1_500_000, candle_budget(request) * 8)
