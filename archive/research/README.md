# Archived research components

These files preserve the original research wizard implementations.

They are not active components of the standalone trading runtime.

## Backtest wizard

Requires a separate GoldenFibo engine, historical market data
providers, SQLite caches and chart generation dependencies.

The original implementation contains external installation paths
and import-time filesystem operations.

Before reactivation:

- Migrate the required engine into the standalone repository.
- Use installation-local historical data and cache paths.
- Remove external repository imports.
- Implement standalone Telegram routing.
- Add isolated regression tests.

## FiboLearn wizard

The original file is a compatibility shim for an external
research subsystem.

Its fallback contains placeholder research states and must not
be treated as a functioning research engine.

## Current scope

The active standalone application supports /trade and /tradespot.

Backtesting and research integration are deferred.

Shared candles.py and marketdata.py remain active and are
preserved for future research and backtesting development.
