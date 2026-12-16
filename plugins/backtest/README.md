# GoldenFib historical backtesting

LocalDex includes standalone historical backtesting through
Telegram `/backtest` and the authenticated WebTrade Backtest page.

No Hermes installation, AI provider, exchange credentials,
or separate backtest service is required for historical replay.

## Installation

Run the standard portable installer or install_dependencies.sh
from the installation directory.

The installer includes Pillow for JPEG charts and prepares
private installation-local storage.

Existing installation names and service names are preserved.
WebTrade retains its existing configuration and default port 9001.

## Historical sources

- Binance spot and USD-M futures.
- Dukascopy historical BID or ASK candles.
- One-minute historical replay.
- BUY, SELL or BOTH ladder directions.

Dates use UTC. Custom end dates are inclusive, subject to
available closed historical data.

Binance AggTrade requests exclude the most recent unsettled
minute. Dukascopy uses completed UTC days.

The ladder percentage is passed to the original GoldenFib
engine using its existing numeric convention.

## Aggressive flow

Candle-derived flow is an estimate based on available taker
volume fields. AggTrade mode uses verified aggregate-trade
coverage for the required historical windows.

Telegram defaults to candle-derived flow. Set the existing
environment variable to select AggTrade mode:

    GOLDENFIBO_BACKTEST_AGGRESSOR_SOURCE=aggtrade

WebTrade exposes the source selection in its backtest form.

Dukascopy does not provide equivalent taker-side analytics.

## Portable storage

All backtest storage belongs to the current installation:

    plugins/backtest/GoldenFib/data/
    plugins/backtest/GoldenFib/outputs/
    plugins/backtest/GoldenFib/jobs/

Historical databases and generated artifacts are excluded
from Git. Data is acquired when needed and reused locally.

The installer does not download historical market data.

## Execution and results

Backtests run in background workers with progress reporting
and cooperative cancellation.

Telegram delivers reports and JPEG charts. WebTrade provides
authenticated results, chart previews and artifact downloads.

Run only one backtest at a time, using either Telegram or
WebTrade. Each frontend has its own in-memory busy guard.
There is no distributed job scheduler or cross-frontend
job recovery.

Completed job metadata is retained in memory for a bounded
number of jobs. Saved reports and charts remain on disk.
There is no automatic artifact or historical-cache deletion.

Cancellation may wait for an ongoing bounded operation.
Publication is not interrupted after it begins.

## Backtest duration limit

The default maximum historical duration is two calendar
years, including leap-year handling.

No configuration entry is required for the default.

To override the limit, add an optional setting to the
current installation's .env:

    BACKTEST_LIMIT_YEARS=2

Use a positive whole number of years.

Telegram and WebTrade use the same installation-local
duration policy. Excessive requests are rejected before
historical acquisition begins.

The candle and replay-event budgets accommodate the
requested duration. Independent acquisition safeguards
remain enforced.

Longer ranges may require substantially more RAM, disk
space and execution time.

## Resource considerations

Historical acquisition can consume significant disk space.
Large date ranges require more memory, storage and time.

Existing engine and acquisition limits remain enforced.
Start with a short historical range on low-memory servers.

## Authentic HTTP regression

Ordinary offline tests do not require historical databases.

The authentic cached HTTP regression requires explicitly
provisioned BTCUSDT spot historical candles and certified
AggTrade coverage for 2025-01-01 UTC.

Enable it only in an isolated qualification installation:

    LOCALDEX_AUTHENTIC_BACKTEST_TEST=1 \
        .venv/bin/python -m pytest \
        tests/test_backtest_web_http.py -q

Do not run this qualification against production storage.

## Scope

GoldenFib historical replay is a simulation and historical
ladder analysis tool. It does not place, cancel or modify
live exchange orders.

Historical results do not guarantee future trading results.
