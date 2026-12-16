"""Portable GoldenFib backtest interaction wizard.

Historical execution is delegated to the shared execution
pipeline. Importing this module does not initialize caches,
discover trading accounts or access the network.
"""
from __future__ import annotations

import os
import re

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from .execution import BacktestRequest, validate_request
from .limits import BacktestLimitError
from .instruments import resolve_binance_instrument


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)

def _today_utc() -> date:
    return _now_utc().date()

def _button(text: str, cb: str) -> Dict[str, str]:
    return {"text": text, "callback_data": cb}

@dataclass
class Screen:
    text: str
    buttons: List[List[Dict[str, str]]] = field(default_factory=list)
    state: str = ""
    attachments: List[str] = field(default_factory=list)

@dataclass
class State:
    step: str = "mode"
    ladder: str = ""
    data_source: str = "binance"
    price_side: str = "bid"
    provider_instrument: str = ""
    market: str = ""
    requested: str = ""
    symbol: str = ""
    display: str = ""
    price: str = ""
    percentage: Decimal = Decimal("0.001")
    day: Optional[int] = None
    month: Optional[int] = None
    year: Optional[int] = None
    end_mode: str = "today"
    end_date: Optional[date] = None
    awaiting_text: Optional[str] = None

class BacktestWizard:

    def __init__(self, *, instrument_resolver=None):
        self._states: Dict[Tuple[Any, ...], State] = {}
        self._screens: Dict[Tuple[Any, ...], Screen] = {}
        self._ready_requests: Dict[
            Tuple[Any, ...], BacktestRequest
        ] = {}
        self._instrument_resolver = (
            resolve_binance_instrument
            if instrument_resolver is None
            else instrument_resolver
        )

    def _state(self, key: Tuple[Any, ...]) -> State:
        return self._states.setdefault(key, State())

    @staticmethod
    def _progress_bar(pct: float, *, width: int = 16) -> str:
        pct = max(0.0, min(100.0, float(pct)))
        filled = int(round((pct / 100.0) * width))
        filled = max(0, min(width, filled))
        return "[" + ("█" * filled) + ("░" * (width - filled)) + f"] {pct:5.1f}%"

    @staticmethod
    def _progress_text(phase: str, pct: float, detail: str = "") -> str:
        labels = {
            "loading_cache": "Checking Historical Cache",
            "downloading_gaps": "Downloading Gaps",
            "validating": "Validating Historical Data",
            "cache_ready": "Historical Data Ready",
            "backtest": "Running Backtest",
            "acquiring_aggtrades": "Acquiring Aggressive Trade Data",
            "processing_aggtrade_metrics": "Processing Aggressive-Flow Metrics",
        }
        label = labels.get(phase, phase.replace("_", " ").title())
        bar = BacktestWizard._progress_bar(pct)
        suffix = f"\n{detail}" if detail else ""
        return f"⏳ {label}\n{bar}{suffix}"

    @staticmethod
    def _progress_from_cache(stats: Dict[str, Any]) -> Tuple[str, float, str]:
        bars_total = int(stats.get("bars_total") or 0)
        bars_from_cache = int(stats.get("bars_from_cache") or 0)
        bars_downloaded = int(stats.get("bars_downloaded") or 0)
        bars_done = bars_from_cache + bars_downloaded
        pct = 100.0 if bars_total <= 0 else min(100.0, 100.0 * bars_done / bars_total)
        detail = ""
        cache_path = stats.get("path")
        if bars_total > 0:
            if bars_downloaded > 0:
                detail = f"Final candles: {bars_total:,}\nFrom cache: {bars_from_cache:,}\nDownloaded: {bars_downloaded:,}"
            else:
                detail = f"{bars_from_cache:,} candles loaded from cache\nDownloaded: 0"
        elif bars_from_cache > 0 or bars_downloaded > 0:
            detail = f"{bars_done:,} candles loaded from cache"
            if bars_downloaded > 0:
                detail += f"\nDownloaded: {bars_downloaded:,}"
        if cache_path:
            detail += ("\n" if detail else "") + f"Cache: {cache_path}"
        return ("cache_ready", pct, detail)

    @staticmethod
    def _progress_from_payload(payload: Dict[str, Any]) -> Tuple[str, float, str]:
        stats = dict(payload.get("stats") or {})
        phase = str(payload.get("stage") or "download")
        requested = int(payload.get("requested_candles") or stats.get("requested_candles") or 0)
        cached = int(payload.get("cached_candles") or stats.get("bars_from_cache") or 0)
        downloaded = int(payload.get("download_done") or payload.get("downloaded_candles") or stats.get("bars_downloaded") or 0)
        download_total = int(payload.get("download_total") or payload.get("missing_candles") or stats.get("download_total") or stats.get("gaps_remaining") or 0)
        final_candles = int(payload.get("final_candles") or stats.get("bars_total") or 0)
        backtest_done = int(payload.get("backtest_done") or payload.get("bars_done") or 0)
        backtest_total = int(payload.get("backtest_total") or payload.get("bars_est") or 0)
        aggtrade_done = int(payload.get("aggtrade_days_done") or 0)
        aggtrade_total = int(payload.get("aggtrade_days_total") or 0)
        cache_path = stats.get("path")

        if phase == "loading_cache":
            if requested > 0:
                pct = min(100.0, 100.0 * cached / requested)
                detail = f"{cached:,} / {requested:,} cached"
                if requested > cached:
                    detail += f"\nMissing: {requested - cached:,}"
            else:
                pct = 0.0
                detail = "Preparing historical request..."
            if cache_path:
                detail += f"\nCache: {cache_path}"
            return phase, pct, detail

        if phase == "downloading_gaps":
            if download_total <= 0:
                detail = "Preparing missing ranges..."
                if cache_path:
                    detail += f"\nCache: {cache_path}"
                return phase, 0.0, detail
            pct = min(100.0, 100.0 * downloaded / download_total)
            detail = f"{downloaded:,} / {download_total:,} missing candles"
            if cached > 0:
                detail += f"\nCached: {cached:,}"
            if cache_path:
                detail += f"\nCache: {cache_path}"
            return phase, pct, detail

        if phase == "cache_ready":
            pct = 100.0
            if final_candles > 0:
                detail = f"Final candles: {final_candles:,}"
                if cached > 0 or downloaded > 0:
                    detail += f"\nFrom cache: {cached:,}\nDownloaded: {downloaded:,}"
            else:
                detail = "Historical Data Ready"
            if cache_path:
                detail += f"\nCache: {cache_path}"
            return phase, pct, detail

        if phase == "backtest":
            if backtest_total > 0:
                pct = min(100.0, 100.0 * backtest_done / backtest_total)
                detail = f"{backtest_done:,} / {backtest_total:,} candles"
            else:
                pct = 0.0
                detail = "Running backtest..."
            return phase, pct, detail

        if phase in {"acquiring_aggtrades", "processing_aggtrade_metrics"}:
            if aggtrade_total > 0:
                pct = min(100.0, 100.0 * aggtrade_done / aggtrade_total)
                detail = f"{aggtrade_done:,} / {aggtrade_total:,} days"
                extra = str(payload.get("detail") or "")
                if extra:
                    detail += f"\n{extra}"
            else:
                pct = float(payload.get("pct") or 0.0)
                detail = str(payload.get("detail") or "Processing aggressive-flow metrics...")
            return phase, pct, detail

        pct = 100.0 if final_candles else 0.0
        return phase, pct, str(payload.get("detail") or "")


    def _nav(self, back: str | None = None) -> List[Dict[str, str]]:
        row: List[Dict[str, str]] = []
        if back:
            row.append(_button("⬅️ Back", f"back:{back}"))
        row.append(_button("✖️ Exit", "exit"))
        return row


    def _screen_source(self) -> Screen:
        return Screen(
            "Choose historical data source:",
            [[_button("Binance", "source:binance"), _button("Dukascopy", "source:dukascopy")], self._nav()],
            "source",
        )

    def _screen_ladder(self) -> Screen:
        return Screen(
            "Choose GoldenFibo backtest side:",
            [
                [_button("🔵 Buy Ladder", "ladder:buy")],
                [_button("🔴 Sell Ladder", "ladder:sell")],
                [_button("⚪ Both", "ladder:both")],
                self._nav("source"),
            ],
            "ladder",
        )

    def _screen_dukascopy_symbol(self) -> Screen:
        return Screen(
            "Choose Dukascopy instrument:",
            [[_button("BTC/USD", "dsymbol:btcusd"), _button("XAU/USD", "dsymbol:xauusd")],
             [_button("XAG/USD", "dsymbol:xagusd"), _button("EUR/USD", "dsymbol:eurusd")],
             [_button("USD/JPY", "dsymbol:usdjpy"), _button("Other", "dsymbol:other")],
             self._nav("ladder")],
            "dukascopy_symbol",
        )

    def _screen_dukascopy_side(self) -> Screen:
        return Screen(
            "Choose Dukascopy replay price side (Bid / Ask):",
            [[_button("Bid", "dside:bid"), _button("Ask", "dside:ask")], self._nav("dukascopy_symbol")],
            "dukascopy_side",
        )

    def _screen_market(self) -> Screen:
        return Screen("Choose Binance market:", [[_button("Spot", "market:spot"), _button("Futures", "market:futures")], self._nav("ladder")], "market")

    def _screen_symbol(self) -> Screen:
        return Screen(
            "Choose instrument:",
            [[_button("BTC", "symbol:BTC"), _button("ETH", "symbol:ETH"), _button("SOL", "symbol:SOL")], [_button("HYPE", "symbol:HYPE"), _button("Other", "symbol:other")], self._nav("market")],
            "symbol",
        )

    def _screen_percentage(self) -> Screen:
        return Screen(
            "Choose ladder percentage (step-0 TP distance):",
            [
                [_button("Default: 0.001", "pct:0.001")],
                [_button("0.0001", "pct:0.0001"), _button("0.001", "pct:0.001"), _button("0.01", "pct:0.01")],
                [_button("0.1", "pct:0.1"), _button("1", "pct:1"), _button("Other", "pct:other")],
                self._nav("instrument"),
            ],
            "percentage",
        )

    def _screen_end_date(self) -> Screen:
        return Screen(
            "Choose backtest end date:",
            [
                [_button("📅 Today", "end:today")],
                [_button("📆 Choose End Date", "end:custom")],
                self._nav("day"),
            ],
            "end_date",
        )

    def _screen_confirm_run(self, st: State) -> Screen:
        start = datetime(st.year or 2026, st.month or 1, st.day or 1, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        end = "Today" if st.end_mode == "today" else (st.end_date.isoformat() if st.end_date else "")
        if st.end_mode == "today" or st.end_date == _today_utc():
            if st.data_source == "dukascopy":
                end += " (last completed UTC day)"
            else:
                end += " (last completed UTC minute)"

        source_line = f"Source: {st.data_source.title()}"
        market_line = f"Market: {st.market}" if st.data_source == "binance" else f"Price side: {st.price_side.title()}"
        return Screen(
            f"Run {st.ladder.upper()} backtest?\n{source_line}\n{st.symbol}\n{market_line}\nPercentage: {st.percentage:g}\nStart: {start}\nEnd: {end}",
            [[_button("▶️ Run backtest", "run")], self._nav("end_date")],
            "confirm_run",
        )


    def _resolve_and_price(
        self, st: State, requested: str
    ) -> Screen:
        st.requested = requested.strip().upper()

        if not re.fullmatch(
            r"[A-Z0-9/]{1,40}", st.requested
        ):
            return Screen(
                "Invalid Binance instrument.",
                [self._nav("symbol")],
                "symbol_error",
            )

        if self._instrument_resolver is None:
            return Screen(
                "Historical instrument resolver unavailable.",
                [self._nav("symbol")],
                "symbol_error",
            )

        try:
            symbol, display, price = (
                self._instrument_resolver(
                    st.market, st.requested
                )
            )
            if not isinstance(symbol, str):
                raise ValueError("Invalid instrument")
            if not re.fullmatch(
                r"[A-Z0-9]{1,40}", symbol
            ):
                raise ValueError("Invalid instrument")
        except Exception:
            return Screen(
                f"Instrument not found: {st.requested}",
                [self._nav("symbol")],
                "symbol_error",
            )

        st.symbol = symbol
        st.display = str(display)
        st.price = str(price or "?")

        return Screen(
            f"Confirm instrument:\n\n"
            f"{st.display}\nPrice: {st.price}\n"
            f"Market: {st.market}",
            [[_button(
                f"✅ {st.symbol} @ {st.price}",
                "confirm:instrument"
            )], self._nav("symbol")],
            "confirm_instrument",
        )

    def build_request(
        self,
        key: Tuple[Any, ...],
        *,
        now: datetime | None = None,
    ) -> BacktestRequest:
        st = self._states.get(key)

        if st is None:
            raise ValueError("No active backtest")

        if None in (st.year, st.month, st.day):
            raise ValueError("Incomplete start date")

        now = _now_utc() if now is None else now

        if now.tzinfo is None:
            raise ValueError("Timezone-aware time required")

        now = now.astimezone(timezone.utc)

        start = datetime(
            st.year, st.month, st.day,
            tzinfo=timezone.utc,
        )

        if start > now:
            raise ValueError(
                "Start date cannot be in the future"
            )

        if st.end_mode == "today":
            if st.data_source == "dukascopy":
                end = datetime.combine(
                    now.date(),
                    datetime.min.time(),
                    tzinfo=timezone.utc,
                )
            else:
                end = now.replace(second=0, microsecond=0)
        elif st.end_mode == "custom":
            if st.end_date is None:
                raise ValueError("Missing end date")
            if st.end_date > now.date():
                raise ValueError(
                    "End date cannot be in the future"
                )
            end = datetime.combine(
                st.end_date + timedelta(days=1),
                datetime.min.time(),
                tzinfo=timezone.utc,
            )

            if st.data_source == "dukascopy":
                closed_before = now.replace(
                    hour=0, minute=0,
                    second=0, microsecond=0,
                )
            else:
                closed_before = now.replace(
                    second=0, microsecond=0,
                )

            end = min(end, closed_before)
        else:
            raise ValueError("Invalid end mode")

        aggressor_source = os.environ.get(
            "GOLDENFIBO_BACKTEST_AGGRESSOR_SOURCE",
            "candle",
        ).strip().lower()

        if aggressor_source not in {
            "candle", "aggtrade"
        }:
            aggressor_source = "candle"

        if st.data_source == "dukascopy":
            aggressor_source = "candle"
        elif aggressor_source == "aggtrade":
            # Match WebTrade's REST settlement boundary.
            latest = now.replace(
                second=0, microsecond=0
            ) - timedelta(minutes=1)
            end = min(end, latest)

        request = BacktestRequest(
            provider=st.data_source,
            symbol=st.symbol,
            side=st.ladder,
            percentage=Decimal(str(st.percentage)),
            start_ms=int(start.timestamp() * 1000),
            end_ms=int(end.timestamp() * 1000),
            market=st.market or "spot",
            price_side=st.price_side,
            aggressor_source=aggressor_source,
        )

        return validate_request(
            request,
            now_ms=int(now.timestamp() * 1000),
        )

    def _handle_callback(self, key: Tuple[Any, ...], suffix: str) -> Screen:
        st = self._state(key)
        if suffix == "exit":
            self.reset(key); return Screen("Backtest closed.", [], "closed")
        if suffix.startswith("back:"):
            target = suffix.split(":", 1)[1]
            if target == "source":
                return self._screen_source()
            if target == "dukascopy_symbol":
                return self._screen_dukascopy_symbol()
            if target == "symbol": return self._screen_symbol()
            if target == "instrument" and st.symbol:
                if st.data_source == "dukascopy":
                    return self._screen_dukascopy_side()
                return Screen(
                    f"Confirm instrument:\n\n{st.display}\nPrice: {st.price}\nMarket: {st.market}",
                    [[_button(f"✅ {st.symbol} @ {st.price}", "confirm:instrument")], self._nav("symbol")],
                    "confirm_instrument",
                )
            if target == "pct": return self._screen_percentage()
            if target == "day":
                st.awaiting_text = "day"
                return Screen("Enter start day of month (1–31):", [self._nav("pct")], "await_day")
            if target == "end_date": return self._screen_end_date()
            if target == "market": return self._screen_market()
            return self._screen_ladder()
        if suffix.startswith("source:"):
            st.data_source = suffix.split(":", 1)[1]
            return self._screen_ladder()
        if suffix.startswith("ladder:"):
            st.ladder = suffix.split(":",1)[1]
            if st.data_source == "dukascopy":
                return self._screen_dukascopy_symbol()
            return self._screen_market()
        if suffix.startswith("market:"):
            st.market = suffix.split(":",1)[1]
            return self._screen_symbol()
        if suffix.startswith("dsymbol:"):
            sym = suffix.split(":", 1)[1]
            if sym == "other":
                st.awaiting_text = "dukascopy_symbol"
                return Screen("Type a validated Dukascopy instrument (example: EURUSD).", [self._nav("dukascopy_symbol")], "await_dukascopy_symbol")
            st.provider_instrument = sym.lower().replace("/", "")
            st.symbol = st.provider_instrument.upper()
            st.display = st.provider_instrument.upper()
            return self._screen_dukascopy_side()
        if suffix.startswith("dside:"):
            st.price_side = suffix.split(":", 1)[1]
            return self._screen_percentage()
        if suffix.startswith("symbol:"):
            sym = suffix.split(":",1)[1]
            if sym == "other":
                st.awaiting_text = "symbol"
                return Screen("Type the Binance instrument symbol/base (example: BTC, BTCUSDT, ETH).", [self._nav("symbol")], "await_symbol")
            return self._resolve_and_price(st, sym)
        if suffix == "confirm:instrument":
            return self._screen_percentage()
        if suffix.startswith("pct:"):
            raw = suffix.split(":",1)[1]
            if raw == "other":
                st.awaiting_text = "percentage"
                return Screen("Type custom ladder percentage (example: 0.001):", [self._nav("pct")], "await_percentage")
            try:
                value = Decimal(raw)
                if not value.is_finite() or not Decimal(0) < value < Decimal(100):
                    raise ValueError
                st.percentage = value
            except Exception:
                return self._screen_percentage()
            st.awaiting_text = "day"
            return Screen(f"Percentage set to {st.percentage:g}.\n\nEnter start day of month (1–31):", [self._nav("pct")], "await_day")
        if suffix == "end:today":
            st.end_mode = "today"
            st.end_date = None
            return self._screen_confirm_run(st)
        if suffix == "end:custom":
            st.end_mode = "custom"
            st.awaiting_text = "end_date"
            return Screen("Enter end date (YYYY-MM-DD):", [self._nav("end_date")], "await_end_date")
        if suffix.startswith("month:"):
            st.month = int(suffix.split(":",1)[1])
            st.awaiting_text = "year"
            return Screen("Enter start year (example: 2026):", [self._nav("day")], "await_year")
        if suffix == "run":
            return Screen(
                "Backtest request ready.",
                [[_button("Exit", "exit")]],
                "ready",
            )
        return self._screen_ladder()

    def _handle_text(self, key: Tuple[Any, ...], text: str) -> Optional[Screen]:
        st = self._state(key)
        what = st.awaiting_text
        if not what:
            return None
        text = (text or "").strip()
        if what == "dukascopy_symbol":
            normalized = text.strip().upper().replace("/", "")
            if not re.fullmatch(r"[A-Z0-9]{1,40}", normalized):
                return Screen("Invalid Dukascopy instrument. Type a symbol like EURUSD:", [self._nav("dukascopy_symbol")], "await_dukascopy_symbol")
            st.awaiting_text = None
            st.provider_instrument = normalized.lower()
            st.symbol = normalized
            st.display = normalized
            return self._screen_dukascopy_side()
        if what == "symbol":
            result = self._resolve_and_price(st, text)

            if result.state == "symbol_error":
                st.awaiting_text = "symbol"
                return Screen(
                    result.text + "\n\nType another Binance instrument:",
                    [self._nav("symbol")],
                    "await_symbol",
                )

            st.awaiting_text = None
            return result
        if what == "percentage":
            try:
                value = Decimal(text)
                if not value.is_finite() or not Decimal(0) < value < Decimal(100):
                    raise ValueError
                st.percentage = value
            except Exception:
                return Screen("Invalid percentage. Enter a number greater than 0 and less than 100, such as 0.001:", [self._nav("pct")], "await_percentage")
            st.awaiting_text = "day"
            return Screen(f"Percentage set to {st.percentage:g}.\n\nEnter start day of month (1–31):", [self._nav("pct")], "await_day")
        if what == "day":
            try:
                day = int(text)
                if not 1 <= day <= 31: raise ValueError
            except Exception:
                return Screen("Invalid day. Enter 1–31:", [self._nav("pct")], "await_day")
            st.day = day; st.awaiting_text = None
            rows=[]
            for a in range(1,13,4):
                rows.append([_button(str(m), f"month:{m}") for m in range(a,a+4)])
            rows.append(self._nav("day"))
            return Screen("Choose start month:", rows, "month")
        if what == "year":
            try:
                year = int(text)
                if not 2017 <= year <= datetime.now(timezone.utc).year: raise ValueError
                datetime(year, st.month or 1, st.day or 1, 0, 1, tzinfo=timezone.utc)
            except Exception:
                return Screen("Invalid year/date. Enter a valid year (example: 2026):", [self._nav("day")], "await_year")
            start_date = date(year, st.month or 1, st.day or 1)
            if start_date > _today_utc():
                return Screen("Start date cannot be in the future. Enter a valid year:", [self._nav("day")], "await_year")
            st.year = year; st.awaiting_text = None
            return self._screen_end_date()
        if what == "end_date":
            try:
                end_date = datetime.strptime(text, "%Y-%m-%d").date()
            except ValueError:
                return Screen("Invalid end date. Use YYYY-MM-DD:", [self._nav("end_date")], "await_end_date")
            start_date = date(st.year or 2026, st.month or 1, st.day or 1)
            if end_date > _today_utc():
                return Screen("End date cannot be in the future. Use YYYY-MM-DD:", [self._nav("end_date")], "await_end_date")
            if end_date < start_date:
                return Screen("End date must be on or after the start date. Use YYYY-MM-DD:", [self._nav("end_date")], "await_end_date")
            st.end_date = end_date
            st.end_mode = "custom"
            st.awaiting_text = None
            return self._screen_confirm_run(st)
        return None


    def _remember(self, key, screen):
        if screen.state == "closed":
            self.reset(key)
        else:
            self._screens[key] = screen
            st = self._states[key]
            st.step = screen.state

            if not screen.state.startswith("await_"):
                st.awaiting_text = None

        return screen

    def open(self, key):
        self.reset(key)
        self._states[key] = State()
        return self._remember(
            key, self._screen_source()
        )

    def reset(self, key):
        self._states.pop(key, None)
        self._screens.pop(key, None)
        self._ready_requests.pop(key, None)

    def take_ready_request(self, key):
        """Consume the validated request at most once."""
        return self._ready_requests.pop(key, None)

    def handle_callback(self, key, suffix):
        screen = self._screens.get(key)

        if screen is None:
            return Screen(
                "Open /backtest to continue.",
                [],
                "closed",
            )

        allowed = {
            button["callback_data"]
            for row in screen.buttons
            for button in row
        }

        if suffix not in allowed:
            return screen

        if suffix == "run":
            try:
                request = self.build_request(key)
            except BacktestLimitError as exc:
                return self._remember(
                    key,
                    Screen(
                        str(exc),
                        [self._nav("end_date")],
                        "error",
                    ),
                )
            except ValueError:
                return self._remember(
                    key,
                    Screen(
                        "Invalid backtest request. "
                        "Check the selected dates and settings.",
                        [self._nav("end_date")],
                        "error",
                    ),
                )

        result = self._handle_callback(key, suffix)

        if suffix == "run" and result.state == "ready":
            self._ready_requests[key] = request

        return self._remember(key, result)

    def handle_text(self, key, text):
        st = self._states.get(key)

        if st is None or not st.awaiting_text:
            return None

        result = self._handle_text(key, text)

        if result is None:
            return None

        return self._remember(key, result)
