"""Portable GoldenFib aggressive-flow analytics.

Mathematical helpers preserved from the original KAM
backtest wizard at commit
6e209c5e42154b8a69d1209d81cfadd27825379b.

No live trading or exchange credentials required.
AggTrade analytics currently operate on verified cache
coverage only. Historical downloads are not initiated here.
"""

from __future__ import annotations

from typing import Any, Dict

from . import service
from .acquisition import coverage


INCOMPLETE_AGGTRADE_COVERAGE = "INCOMPLETE_AGGTRADE_COVERAGE"
UNAVAILABLE_DUKASCOPY = "UNAVAILABLE_DUKASCOPY"


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default

def _leg_ts_ms(leg: Any) -> int:
    ts = getattr(leg, "ts", None)
    if ts is None:
        ts = getattr(leg, "ts_ms", None)
    if ts is None:
        raise AttributeError("leg has neither ts nor ts_ms")
    return int(ts)

def _active_ladder_start_ts(state) -> int:
    """Return the timestamp of the currently open cycle's P0 leg.

    Closed cycles/ladders must not contribute to ladder VWAP/POC or the
    ladder volume area. ``replay_ohlc`` replaces ``state.legs`` whenever a TP
    closes a cycle and chains a new P0, so the first current leg is the active
    P0 open time.

    Ladder VWAP and Ladder POC MUST share this exact start timestamp.
    """
    if not getattr(state, "legs", None):
        raise ValueError("active ladder has no open P0 leg")
    return _leg_ts_ms(state.legs[0])

def _active_step_start_ts(state) -> int:
    """Return the timestamp when the current active step P(n) became filled.

    ``state.legs[-1]`` is the highest filled step for the open cycle. Active
    Step VWAP and Active Step POC MUST share this exact start timestamp.
    When only P0 is open, this equals the ladder (P0) start.
    """
    if not getattr(state, "legs", None):
        raise ValueError("active ladder has no open step leg")
    return _leg_ts_ms(state.legs[-1])

def _unavailable_aggressor(status: str = INCOMPLETE_AGGTRADE_COVERAGE) -> Dict[str, Any]:
    return {
        "status": status,
        "trade_count": 0.0,
        "missing_side_count": 0.0,
        "total_volume": 0.0,
        "buy_base": 0.0,
        "sell_base": 0.0,
        "buy_volume": 0.0,
        "sell_volume": 0.0,
        "all_vwap": None,
        "buy_vwap": None,
        "sell_vwap": None,
        "delta": None,
        "delta_ratio": None,
    }

def _normalize_sql_aggressor_metrics(metrics: Dict[str, Any]) -> Dict[str, Any]:
    """Convert AggTradeCache SQL aggregates to the wizard display shape."""
    status = str(metrics.get("status") or "EMPTY")
    buy_base = _safe_float(metrics.get("buy_qty") if "buy_qty" in metrics else metrics.get("buy_base"))
    sell_base = _safe_float(metrics.get("sell_qty") if "sell_qty" in metrics else metrics.get("sell_base"))
    total_default = buy_base + sell_base
    total = _safe_float(
        metrics.get("total_qty") if "total_qty" in metrics else metrics.get("total_base"),
        total_default,
    )
    return {
        "status": "COMPLETE" if status in {"COMPLETE", "EMPTY"} else status,
        "trade_count": _safe_float(metrics.get("trade_count")),
        "missing_side_count": 0.0,
        "total_volume": total,
        "buy_base": buy_base,
        "sell_base": sell_base,
        "buy_volume": buy_base,
        "sell_volume": sell_base,
        "all_vwap": None,
        "buy_vwap": metrics.get("buy_vwap"),
        "sell_vwap": metrics.get("sell_vwap"),
        "delta": metrics.get("delta"),
        "delta_ratio": metrics.get("delta_ratio"),
    }

def _aggressor_metrics_from_candles(
    candles, start_ms: int, end_ms_exclusive: int | None = None
) -> Dict[str, Any]:
    """Canonical /backtest aggressive-flow metrics from Binance 1m kline primitives.

    Kline row layout (matches ``goldenfibo.KlineCache.read_range``):
        [open_time, open, high, low, close, volume, close_time,
         quote_volume, trades, taker_buy_base, taker_buy_quote, ignore]
    """
    buy_base = sell_base = buy_quote = sell_quote = 0.0
    start = int(start_ms)
    end = None if end_ms_exclusive is None else int(end_ms_exclusive)
    count = 0
    for k in candles:
        ts = int(k[0])
        if ts < start:
            continue
        if end is not None and ts >= end:
            continue
        base = _safe_float(k[5])
        if base <= 0 or len(k) <= 10:
            # Older test/cache rows may omit Binance taker-buy fields. The
            # replay remains valid, but candle-derived flow is unavailable.
            continue
        tbb = _safe_float(k[9])
        tbq = _safe_float(k[10])
        quote = _safe_float(k[7])
        count += 1
        buy_base += tbb
        sell_base += base - tbb
        buy_quote += tbq
        sell_quote += quote - tbq
    total = buy_base + sell_base
    delta = buy_base - sell_base
    status = "COMPLETE" if total > 0 else ("EMPTY" if count == 0 else "COMPLETE")
    return {
        "status": status,
        "buy_base": buy_base,
        "sell_base": sell_base,
        "total_base": total,
        "buy_quote": buy_quote,
        "sell_quote": sell_quote,
        "buy_vwap": (buy_quote / buy_base) if buy_base > 0 else None,
        "sell_vwap": (sell_quote / sell_base) if sell_base > 0 else None,
        "delta": delta,
        "delta_ratio": (delta / total) if total > 0 else None,
    }

def _step_aggressor_metrics_from_candles(candles, state, step: int) -> Dict[str, Any] | None:
    """Per-completed-step snapshot from candles. Window = [leg_i.ts_ms, leg_(i+1).ts_ms)."""
    legs = list(getattr(state, "legs", None) or [])
    leg = None
    for L in legs:
        if int(getattr(L, "step", -1)) == int(step):
            leg = L
            break
    if leg is None:
        return None
    try:
        start_ts = _leg_ts_ms(leg)
    except AttributeError:
        return None
    # Find the next leg's ts to bound the window exclusive on the right.
    leg_indexes = sorted(range(len(legs)), key=lambda i: _leg_ts_ms(legs[i]))
    end_ts = None
    for idx in leg_indexes:
        if int(getattr(legs[idx], "step", -1)) == int(step):
            nxt = idx + 1
            if nxt < len(leg_indexes):
                end_ts = _leg_ts_ms(legs[leg_indexes[nxt]])
            break
    return _aggressor_metrics_from_candles(candles, start_ts, end_ts)

def _active_step_aggressor_metrics_from_candles(candles, state) -> Dict[str, Any]:
    """Active (current) step window = [leg_last.ts_ms, last_complete_candle_open_time + 60_000)."""
    legs = list(getattr(state, "legs", None) or [])
    if not legs:
        return _aggressor_metrics_from_candles([], 0, None)
    last_leg = max(legs, key=lambda L: _leg_ts_ms(L))
    start_ts = _leg_ts_ms(last_leg)
    if not candles:
        return _aggressor_metrics_from_candles([], start_ts, None)
    last_complete_open = int(candles[-1][0])
    end_ts = last_complete_open + 60_000
    return _aggressor_metrics_from_candles(candles, start_ts, end_ts)

def _ladder_aggressor_metrics_from_candles(candles, state) -> Dict[str, Any]:
    """Ladder window = [P0.ts_ms, last_complete_candle_open_time + 60_000)."""
    legs = list(getattr(state, "legs", None) or [])
    if not legs:
        return _aggressor_metrics_from_candles([], 0, None)
    p0_leg = min(legs, key=lambda L: _leg_ts_ms(L))
    start_ts = _leg_ts_ms(p0_leg)
    if not candles:
        return _aggressor_metrics_from_candles([], start_ts, None)
    end_ts = int(candles[-1][0]) + 60_000
    return _aggressor_metrics_from_candles(candles, start_ts, end_ts)

def _per_step_aggressor_table(candles, state) -> Dict[int, Dict[str, Any]]:
    """Build a dict[step] -> aggressor snapshot for every completed leg, plus
    the current active leg's snapshot using the active-step window.

    Each entry contains both scopes so the per-step history table can show
    both L (ladder cumulative) and S (step window) values:
        - "buy_vwap" / "sell_vwap" / "delta_ratio" / "buy_base" / "sell_base":
              step-window metrics (current step only)
        - "ladder_buy_vwap" / "ladder_sell_vwap" / "ladder_delta_ratio"
          / "ladder_buy_base" / "ladder_sell_base":
              cumulative metrics from P0 through that step's end boundary
    """
    out: Dict[int, Dict[str, Any]] = {}
    legs = list(getattr(state, "legs", None) or [])
    leg_indexes = sorted(range(len(legs)), key=lambda i: _leg_ts_ms(legs[i]))
    # P0 start timestamp (anchor for cumulative ladder metrics).
    p0_ts = _leg_ts_ms(legs[leg_indexes[0]]) if leg_indexes else 0

    for idx_pos, idx in enumerate(leg_indexes):
        leg = legs[idx]
        step_n = int(getattr(leg, "step", -1))
        leg_ts = _leg_ts_ms(leg)
        # Step window: [leg_ts, next_leg_ts) — end boundary is the next leg's ts,
        # or candles[-1][0] + 60_000 for the highest filled (active) leg.
        if idx_pos + 1 < len(leg_indexes):
            end_ts = _leg_ts_ms(legs[leg_indexes[idx_pos + 1]])
            is_active = False
        else:
            end_ts = int(candles[-1][0]) + 60_000 if candles else leg_ts + 60_000
            is_active = True
        step_snap = _aggressor_metrics_from_candles(candles, leg_ts, end_ts)
        # Ladder cumulative metrics from P0 through this step's end boundary.
        ladder_snap = _aggressor_metrics_from_candles(candles, p0_ts, end_ts)
        merged = dict(step_snap)
        merged["ladder_buy_vwap"] = ladder_snap.get("buy_vwap")
        merged["ladder_sell_vwap"] = ladder_snap.get("sell_vwap")
        merged["ladder_delta_ratio"] = ladder_snap.get("delta_ratio")
        merged["ladder_buy_base"] = ladder_snap.get("buy_base")
        merged["ladder_sell_base"] = ladder_snap.get("sell_base")
        merged["is_active"] = is_active
        out[step_n] = merged
    return out

def _per_step_aggressor_table_from_cache(
    cache: Any,
    market: str,
    symbol: str,
    state: Any,
    metric_end_ms: int,
) -> Dict[int, Dict[str, Any]]:
    """Per-step aggressive-flow table via SQL aggregates, no trade materialization."""
    out: Dict[int, Dict[str, Any]] = {}
    legs = sorted(list(getattr(state, "legs", None) or []), key=_leg_ts_ms)
    if not legs:
        return out
    p0_ts = _leg_ts_ms(legs[0])
    final_end_inclusive = int(metric_end_ms)
    for idx, leg in enumerate(legs):
        step_n = int(getattr(leg, "step", idx))
        start = _leg_ts_ms(leg)
        end_inclusive = (_leg_ts_ms(legs[idx + 1]) - 1) if idx + 1 < len(legs) else final_end_inclusive
        step_snap = _cache_aggressor_metrics(cache, market, symbol, start, end_inclusive)
        ladder_snap = _cache_aggressor_metrics(cache, market, symbol, p0_ts, end_inclusive)
        row = dict(step_snap)
        row["ladder_buy_vwap"] = ladder_snap.get("buy_vwap")
        row["ladder_sell_vwap"] = ladder_snap.get("sell_vwap")
        row["ladder_delta_ratio"] = ladder_snap.get("delta_ratio")
        row["ladder_buy_base"] = ladder_snap.get("buy_base")
        row["ladder_sell_base"] = ladder_snap.get("sell_base")
        row["is_active"] = idx == len(legs) - 1
        out[step_n] = row
    return out


def _cache_aggressor_metrics(
    cache, market, symbol, start_ms, end_ms
):
    """SQL-only aggregation over inclusive timestamps."""
    if int(end_ms) < int(start_ms):
        return _normalize_sql_aggressor_metrics(
            {"status": "EMPTY"}
        )

    return _normalize_sql_aggressor_metrics(
        cache.aggregate_aggressive_metrics(
            market,
            symbol,
            int(start_ms),
            int(end_ms),
        )
    )


class _SnapshotMetrics:
    """Bind all SQL metric queries to one read snapshot."""

    def __init__(self, cache, conn):
        self._cache = cache
        self._conn = conn
        self._memo = {}

    def aggregate_aggressive_metrics(
        self, market, symbol, start_ms, end_ms
    ):
        key = (market, symbol, start_ms, end_ms)

        if key not in self._memo:
            self._memo[key] = (
                self._cache.aggregate_aggressive_metrics_on_connection(
                    self._conn,
                    market,
                    symbol,
                    start_ms,
                    end_ms,
                )
            )

        return self._memo[key]


def calculate_aggressive_flow(
    candles,
    state,
    *,
    provider="binance",
    source="candle",
    market="spot",
    symbol=None,
    cache=None,
):
    """Calculate flow for the currently active ladder.

    Candles must be chronological Binance 1m kline rows.
    AggTrade cache intervals use inclusive milliseconds.
    Candle intervals retain the original exclusive end.

    This function never downloads historical trades.
    """
    if provider not in {"binance", "dukascopy"}:
        raise ValueError("Unsupported historical provider")

    if source not in {"candle", "aggtrade"}:
        raise ValueError("Unsupported aggressive-flow source")

    if market not in {"spot", "futures"}:
        raise ValueError("Unsupported Binance market")

    result = {
        "provider": provider,
        "source": source,
        "status": "EMPTY",
        "ladder": _unavailable_aggressor("EMPTY"),
        "step": _unavailable_aggressor("EMPTY"),
        "per_step": {},
        "coverage": None,
    }

    if provider == "dukascopy":
        result.update(
            status=UNAVAILABLE_DUKASCOPY,
            ladder=_unavailable_aggressor(
                UNAVAILABLE_DUKASCOPY
            ),
            step=_unavailable_aggressor(
                UNAVAILABLE_DUKASCOPY
            ),
        )
        return result

    if not candles or not getattr(state, "legs", None):
        return result

    if source == "candle":
        ladder = _ladder_aggressor_metrics_from_candles(
            candles, state
        )
        step = _active_step_aggressor_metrics_from_candles(
            candles, state
        )
        result.update(
            status=ladder["status"],
            ladder=ladder,
            step=step,
            per_step=_per_step_aggressor_table(
                candles, state
            ),
        )
        return result

    symbol = symbol or getattr(state, "symbol", None)

    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("Symbol required for AggTrade")

    symbol = symbol.strip().upper()

    ladder_start = _active_ladder_start_ts(state)
    step_start = _active_step_start_ts(state)
    metric_end = int(candles[-1][0]) + 60_000 - 1
    required_start = min(ladder_start, step_start)

    leg_times = [_leg_ts_ms(leg) for leg in state.legs]

    if (
        leg_times != sorted(leg_times)
        or leg_times[0] < 0
        or leg_times[-1] > metric_end
    ):
        raise ValueError("INVALID_AGGTRADE_LEG_TIMESTAMPS")

    result["coverage"] = {
        "required_start_ms": required_start,
        "required_end_ms": metric_end,
        "covered": False,
    }

    def incomplete():
        result.update(
            status=INCOMPLETE_AGGTRADE_COVERAGE,
            ladder=_unavailable_aggressor(),
            step=_unavailable_aggressor(),
            per_step={},
        )
        return result

    if metric_end < required_start:
        return incomplete()

    if cache is None:
        cache = service.open_aggtrade_cache()

    with coverage.analytics_snapshot(cache) as conn:
        if not coverage.coverage_covers_on_connection(
            conn, market, symbol, required_start, metric_end
        ):
            return incomplete()

        snapshot = _SnapshotMetrics(cache, conn)

        ladder = _cache_aggressor_metrics(
            snapshot, market, symbol, ladder_start, metric_end
        )
        step = _cache_aggressor_metrics(
            snapshot, market, symbol, step_start, metric_end
        )
        per_step = _per_step_aggressor_table_from_cache(
            snapshot, market, symbol, state, metric_end
        )

    result["coverage"]["covered"] = True

    result.update(
        status=ladder["status"],
        ladder=ladder,
        step=step,
        per_step=per_step,
    )

    return result
