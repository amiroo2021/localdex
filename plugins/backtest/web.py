"""Portable WebTrade backtest form and request validation."""

from __future__ import annotations

import html
import re

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from .execution import BacktestRequest, validate_request


FORM_FIELDS = frozenset({
    "csrf",
    "provider",
    "market",
    "price_side",
    "symbol",
    "side",
    "percentage",
    "start_date",
    "end_date",
    "aggressor_source",
})


def esc(value):
    return html.escape(str(value), quote=True)


def _date(value):
    if not isinstance(value, str):
        raise ValueError("Invalid date")

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("Use YYYY-MM-DD dates")

    return date.fromisoformat(value)


def _midnight(value):
    return datetime(
        value.year,
        value.month,
        value.day,
        tzinfo=timezone.utc,
    )


def parse_request(form, *, now=None):
    """Convert an authenticated form into a validated request.

    Explicit end dates are inclusive UTC calendar dates.
    A blank end date means the latest eligible historical data.
    """

    if set(form) != FORM_FIELDS:
        raise ValueError("Invalid backtest form fields")

    if any(
        not isinstance(value, str) or len(value) > 256
        for value in form.values()
    ):
        raise ValueError("Invalid backtest form value")

    if now is None:
        now = datetime.now(timezone.utc)

    if now.tzinfo is None:
        raise ValueError("Timezone-aware clock required")

    now = now.astimezone(timezone.utc)

    provider = form["provider"]
    market = form["market"]
    price_side = form["price_side"]
    source = form["aggressor_source"]

    if provider not in {"binance", "dukascopy"}:
        raise ValueError("Invalid historical provider")

    if market not in {"spot", "futures"}:
        raise ValueError("Invalid market")

    if price_side not in {"bid", "ask"}:
        raise ValueError("Invalid price side")

    if source not in {"candle", "aggtrade"}:
        raise ValueError("Invalid aggressive flow source")

    symbol = form["symbol"].strip().upper()

    if provider == "binance":
        symbol = symbol.replace("/", "")

    if not re.fullmatch(r"[A-Z0-9]{1,40}", symbol):
        raise ValueError("Invalid instrument")

    if provider == "dukascopy":
        market = "spot"
        source = "candle"
        latest = _midnight(now.date())
    else:
        price_side = "bid"

        latest = now.replace(
            second=0,
            microsecond=0,
        )

        if source == "aggtrade":
            # Keep the final minute outside the REST
            # settlement delay.
            latest -= timedelta(minutes=1)

    start = _midnight(_date(form["start_date"]))

    if form["end_date"]:
        requested_end = _date(form["end_date"])

        if requested_end > now.date():
            raise ValueError("End date is in the future")

        end = min(
            _midnight(
                requested_end + timedelta(days=1)
            ),
            latest,
        )
    else:
        end = latest

    raw_percentage = form["percentage"].strip()

    if not re.fullmatch(
        r"(?:\d{1,3}(?:\.\d{1,18})?|\.\d{1,18})",
        raw_percentage,
    ):
        raise ValueError("Invalid ladder percentage")

    try:
        percentage = Decimal(raw_percentage)
    except InvalidOperation:
        raise ValueError("Invalid ladder percentage") from None

    request = BacktestRequest(
        provider=provider,
        market=market,
        price_side=price_side,
        symbol=symbol,
        side=form["side"],
        percentage=percentage,
        start_ms=int(start.timestamp() * 1000),
        end_ms=int(end.timestamp() * 1000),
        aggressor_source=source,
    )

    return validate_request(
        request,
        now_ms=int(now.timestamp() * 1000),
    )


def _select(name, options, selected):
    result = [
        '<select id="' + esc(name)
        + '" name="' + esc(name) + '">'
    ]

    for value, label in options:
        result.append(
            '<option value="' + esc(value) + '"'
            + (' selected' if value == selected else '')
            + '>' + esc(label) + '</option>'
        )

    result.append('</select>')

    return "".join(result)


def form_content(csrf, *, values=None, error=""):
    """Render form content using existing WebTrade CSS."""

    defaults = {
        "provider": "binance",
        "market": "futures",
        "price_side": "bid",
        "symbol": "BTCUSDT",
        "side": "BOTH",
        "percentage": "0.001",
        "start_date": "",
        "end_date": "",
        "aggressor_source": "candle",
    }

    if values:
        for key in defaults:
            if key in values:
                defaults[key] = values[key]

    v = defaults

    parts = [
        '<h2>GoldenFib Backtest</h2>',
        '<p class="muted">Historical replay and ladder '
        'analytics. No live trading operations.</p>',
    ]

    if error:
        parts.append(
            '<p class="error" role="alert">'
            + esc(error) + '</p>'
        )

    parts.extend([
        '<form method="post" action="/backtest/start">',
        '<input type="hidden" name="csrf" value="'
        + esc(csrf) + '">',

        '<p><label for="provider">Historical provider</label>',
        _select("provider", [
            ("binance", "Binance"),
            ("dukascopy", "Dukascopy"),
        ], v["provider"]),
        '</p>',

        '<p><label for="market">Binance market</label>',
        _select("market", [
            ("spot", "Spot"),
            ("futures", "Futures"),
        ], v["market"]),
        '</p>',

        '<p><label for="price_side">'
        'Dukascopy price side</label>',
        _select("price_side", [
            ("bid", "BID"),
            ("ask", "ASK"),
        ], v["price_side"]),
        '</p>',

        '<p><label for="symbol">Instrument</label>',
        '<input id="symbol" name="symbol" required '
        'maxlength="40" value="' + esc(v["symbol"]) + '">',
        '<small>Examples: BTCUSDT, ETHUSDT, SOLUSDT, '
        'BTCUSD, XAUUSD, EURUSD.</small></p>',

        '<p><label for="side">Direction</label>',
        _select("side", [
            ("BUY", "BUY"),
            ("SELL", "SELL"),
            ("BOTH", "BOTH"),
        ], v["side"]),
        '</p>',

        '<p><label for="percentage">'
        'Ladder percentage (engine value)</label>',
        '<input id="percentage" name="percentage" '
        'list="percentage-presets" inputmode="decimal" '
        'required maxlength="24" value="'
        + esc(v["percentage"]) + '">',
        '<datalist id="percentage-presets">',
        *[
            '<option value="' + value + '">'
            for value in (
                "0.0001", "0.001", "0.01", "0.1", "1"
            )
        ],
        '</datalist>',
        '<small>0.001 = 0.1% step-0 TP distance.</small></p>',

        '<p><label for="start_date">Start date (UTC)</label>',
        '<input id="start_date" name="start_date" '
        'type="date" required value="'
        + esc(v["start_date"]) + '"></p>',

        '<p><label for="end_date">End date (UTC)</label>',
        '<input id="end_date" name="end_date" '
        'type="date" value="' + esc(v["end_date"]) + '">',
        '<small>Inclusive date. Leave blank for Today. '
        'Only eligible historical data is included.</small></p>',

        '<p><label for="aggressor_source">'
        'Aggressive flow source (Binance)</label>',
        _select("aggressor_source", [
            ("candle", "Candle-derived estimate"),
            ("aggtrade", "Verified AggTrades"),
        ], v["aggressor_source"]),
        '<small>Verified AggTrades may require '
        'additional historical downloads. '
        'Dukascopy taker-side analytics are unavailable.'
        '</small></p>',

        '<button type="submit">Run Backtest</button>',
        '</form>',
    ])

    return "".join(parts)
