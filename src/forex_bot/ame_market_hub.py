"""AME MarketHub — tick fan-in -> per-symbol/TF bar fan-out (spec section 5).

Composes the frozen ``BarBuilder`` (REQ AME-16: compose, don't modify).
Per-symbol fault containment (NFR-7, council K6): a malformed tick or a
bar-builder exception on one symbol is contained and counted — other
symbols keep evaluating, and the incident is logged for the journal bus.

Bar-close fan-out callbacks are the Slice B strategy-slot seam: Slice A
registers none by default, it only exposes the registration API.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from adapters.ctrader.bar_builder import BarBuilder

logger = logging.getLogger("ayumi.ame.market_hub")

#: Bar-close callback signature: (bar_key "SYMBOL:period", bar dict).
BarCallback = Callable[[str, dict], None]

#: Consecutive bar-builder exceptions tolerated per symbol before the
#: circuit breaker opens and that symbol's ticks are suppressed
#: (card afbe0697: one poison storm produced 63k contained exceptions —
#: the breaker caps the storm at one summary per episode).
DEFAULT_BREAKER_THRESHOLD = 10


class MarketHub:
    """Aggregates ticks into bars per symbol/TF with contained failures."""

    def __init__(
        self,
        max_bars: int = 500,
        breaker_threshold: int = DEFAULT_BREAKER_THRESHOLD,
    ) -> None:
        self._builder = BarBuilder(max_bars=max_bars)
        self._lock = threading.Lock()
        self._symbols: set[str] = set()
        self._bar_callbacks: list[BarCallback] = []
        self._tick_counts: dict[str, int] = {}
        self._error_counts: dict[str, int] = {}
        # Per-symbol consecutive-error circuit breaker (card afbe0697 D4):
        self._breaker_threshold = max(1, int(breaker_threshold))
        self._consecutive_errors: dict[str, int] = {}
        self._breaker_open: dict[str, Any] = {}  # symbol → trip-period start
        self._suppressed_ticks: dict[str, int] = {}
        # Per-symbol finest timeframe (card f645baab / afbe0697 LOW-1):
        # the breaker re-arm boundary uses the SYMBOL's own min TF, not a
        # hub-global min, so mixed-TF hubs re-arm each symbol at its own
        # bar boundary.
        self._symbol_min_tf: dict[str, int] = {}

    def attach_symbol(self, symbol: str, timeframes: tuple[int, ...]) -> None:
        """Register a symbol and its bar timeframes (idempotent per timeframe)."""
        normalized = symbol.strip().upper()
        if not normalized:
            raise ValueError("attach_symbol: empty symbol")
        for tf in timeframes:
            self._builder.add_timeframe(normalized, int(tf))
        with self._lock:
            self._symbols.add(normalized)
            self._tick_counts.setdefault(normalized, 0)
            self._error_counts.setdefault(normalized, 0)
            # Track this symbol's finest TF (min across attach calls).
            own_min = self._symbol_min_tf.get(normalized)
            batch_min = min(int(t) for t in timeframes) if timeframes else None
            if batch_min is not None and (own_min is None or batch_min < own_min):
                self._symbol_min_tf[normalized] = batch_min
        logger.info(
            "[AME Market] attached symbol=%s timeframes=%s", normalized, list(timeframes)
        )

    def register_bar_callback(self, callback: BarCallback) -> None:
        """Register a bar-close fan-out receiver (Slice B slot seam)."""
        with self._lock:
            self._bar_callbacks.append(callback)

    def ingest_tick(self, tick: Any, symbol: str) -> list[str]:
        """Ingest one tick; return completed bar keys.

        NFR-7 fault containment: a malformed tick, an unknown symbol, or a
        bar-builder exception is counted + logged and swallowed here — it
        must never propagate into the feed callback chain and never halt
        evaluation on other symbols.
        """
        normalized = str(symbol or "").strip().upper()
        if not normalized:
            self._count_error("UNKNOWN", "empty symbol on tick")
            return []
        with self._lock:
            known = normalized in self._symbols
        if not known:
            # Wiring bug (feed delivered a symbol we never attached):
            # contained + counted, not raised (NFR-7).
            self._count_error(normalized, "tick for unattached symbol")
            return []
        with self._lock:
            trip_period = self._breaker_open.get(normalized)
        if trip_period is not None:
            # Card afbe0697 D4: breaker OPEN for this symbol — suppress its
            # ticks quietly (counted, NOT logged per tick), until the next
            # bar boundary re-arms it.
            now_period = self._bar_period(getattr(tick, "timestamp", None), normalized)
            if now_period is not None and (
                trip_period is None or now_period > trip_period
            ):
                self._rearm_breaker(normalized)  # boundary reached — fresh start
            else:
                with self._lock:
                    self._suppressed_ticks[normalized] = (
                        self._suppressed_ticks.get(normalized, 0) + 1
                    )
                return []
        if not self._tick_is_usable(tick):
            self._count_error(normalized, "malformed tick (missing timestamp/price)")
            return []
        try:
            completed = self._builder.process_tick(tick, normalized)
        except Exception as exc:  # contained per NFR-7 — never halt the feed
            self._count_error(normalized, f"bar-builder exception: {exc}")
            with self._lock:
                consecutive = self._consecutive_errors.get(normalized, 0) + 1
                self._consecutive_errors[normalized] = consecutive
                already_open = normalized in self._breaker_open
            if consecutive >= self._breaker_threshold and not already_open:
                self._trip_breaker(normalized, tick)
            return []
        with self._lock:
            self._tick_counts[normalized] = self._tick_counts.get(normalized, 0) + 1
            self._consecutive_errors[normalized] = 0  # success breaks the streak
        self._fan_out(completed)
        return completed

    def stats(self) -> dict:
        """Per-symbol tick/error counts + bar counts for status.json."""
        with self._lock:
            # Error-only symbols (ticks for symbols we never attached) must
            # surface in stats too — they are wiring bugs looking for eyes.
            symbols = sorted(set(self._symbols) | set(self._error_counts))
            tick_counts = dict(self._tick_counts)
            error_counts = dict(self._error_counts)
        bar_counts: dict[str, int] = {}
        for symbol in symbols:
            for tf in sorted(self._builder.timeframes):
                key = f"{symbol}:{tf}"
                bar_counts[key] = self._builder.bar_count(symbol, tf)
        total_errors = sum(error_counts.values())
        return {
            "symbols": {
                s: {
                    "ticks": tick_counts.get(s, 0),
                    "errors": error_counts.get(s, 0),
                }
                for s in symbols
            },
            "bar_counts": bar_counts,
            "total_bars": sum(bar_counts.values()),
            "total_errors": total_errors,
        }

    # ── internals ──────────────────────────────────────────────────────────

    @staticmethod
    def _tick_is_usable(tick: Any) -> bool:
        """Duck-typed Tick protocol check (bid/ask/mid/timestamp)."""
        ts = getattr(tick, "timestamp", None)
        if ts is None:
            return False
        has_price = any(
            getattr(tick, field_name, None) is not None
            for field_name in ("bid", "ask", "mid")
        )
        return has_price

    def _count_error(self, symbol: str, reason: str) -> None:
        with self._lock:
            self._error_counts[symbol] = self._error_counts.get(symbol, 0) + 1
        logger.warning("[AME Market] contained error symbol=%s reason=%s", symbol, reason)

    # ── per-symbol circuit breaker (card afbe0697 D4) ─────────────────────

    def _bar_period(self, ts: Any, symbol: str | None = None) -> Any:
        """Bar-period start for a timestamp at the SYMBOL's finest timeframe.

        Card f645baab (afbe0697 LOW-1): keyed by normalized symbol so a
        mixed-TF hub re-arms each symbol at its own bar boundary; unknown
        symbols fall back to the hub-global min (previous behavior).
        """
        if ts is None:
            return None
        if symbol is not None:
            normalized = str(symbol or "").strip().upper()
            with self._lock:
                own_min = self._symbol_min_tf.get(normalized)
            if own_min is not None:
                tf = own_min
            else:
                timeframes = self._builder.timeframes
                tf = min(timeframes) if timeframes else 1
        else:
            timeframes = self._builder.timeframes
            tf = min(timeframes) if timeframes else 1
        try:
            return BarBuilder._bar_period_start(ts, tf)
        except (TypeError, ValueError, AttributeError, OSError):
            return None

    def _trip_breaker(self, symbol: str, tick: Any) -> None:
        """Open the breaker for symbol: ONE summary for the whole storm."""
        trip_period = self._bar_period(getattr(tick, "timestamp", None), symbol)
        with self._lock:
            self._breaker_open[symbol] = trip_period
            self._suppressed_ticks.setdefault(symbol, 0)
        # While open, suppressed ticks are counted but never logged — this
        # error summary is the one loud record for the entire episode.
        logger.error(
            "[AME Market] circuit breaker OPEN symbol=%s after %d consecutive "
            "bar-builder exceptions — suppressing that symbol's ticks until "
            "the next bar boundary",
            symbol,
            self._breaker_threshold,
        )

    def _rearm_breaker(self, symbol: str) -> None:
        """Close the breaker at a bar boundary; resume tick processing."""
        with self._lock:
            self._breaker_open.pop(symbol, None)
            self._consecutive_errors[symbol] = 0
            suppressed = self._suppressed_ticks.pop(symbol, 0)
        logger.warning(
            "[AME Market] circuit breaker RE-ARMED symbol=%s at bar boundary "
            "(ticks suppressed while open: %d)",
            symbol,
            suppressed,
        )

    def _fan_out(self, completed_keys: list[str]) -> None:
        if not completed_keys:
            return
        with self._lock:
            callbacks = list(self._bar_callbacks)
        for key in completed_keys:
            symbol, _, tf = key.partition(":")
            bars = self._builder.get_bars(symbol, int(tf))
            if not bars:
                continue
            bar = bars[-1]
            for callback in callbacks:
                try:
                    callback(key, bar)
                except Exception as exc:
                    # Receiver faults are contained too (NFR-7); the hub and
                    # other receivers keep working.
                    logger.error(
                        "[AME Market] bar callback error key=%s: %s", key, exc
                    )


