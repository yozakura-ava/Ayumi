"""Per-(symbol, timeframe) data-depth admission rules (card a0165343 AC2).

The strategy-factory fan-out runner MUST gate every candidate cell through
:func:`assert_admitted` before running a walk-forward. A non-admitted
(symbol, timeframe) is skipped and REPORTED, never silently run on a shallow
window (council finding, sprint 2026-10-26-strategy-production phase 0c).

Rules (ratified for the 2026-10-26 sprint, card AC2):

=================  ==============  =====================================
timeframe          minimum bars    rationale
=================  ==============  =====================================
H1                 >= 8,000        ~11+ months of ~23h/day spot candles
M15                >= 20,000       ~7+ months (walk-forward window fit)
M5                 >= 50,000       ~8.5+ months (scalp-cell statistics)
=================  ==============  =====================================

OR-branch: a combo whose stored window spans at least ``MIN_WINDOW_MONTHS``
(12) months is admitted even below the bar-count minimum (thin holiday
months, short broker outages) -- depth of TIME is the underlying requirement;
bar counts are the cheap proxy.

Unknown timeframes FAIL CLOSED (never admit silently).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable

# ── Rules (single source of truth; the fan-out runner reads THESE) ────────────

MIN_BARS: dict[str, int] = {
    "H1": 8_000,
    "M15": 20_000,
    "M5": 50_000,
}
MIN_WINDOW_MONTHS = 12.0
DAYS_PER_MONTH = 30.4375  # mean Gregorian month

BROKER = "ctrader"  # matches market_bars partitioning used by the backfill


class DataDepthError(RuntimeError):
    """Raised when a (symbol, timeframe) fails the data-depth admission rule."""


# ── Status model ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AdmissionStatus:
    """Result of evaluating one (symbol, timeframe) against the rules."""

    symbol: str
    timeframe: str
    bar_count: int
    first_bar: datetime | None = None
    last_bar: datetime | None = None
    passed: bool = False
    reasons: list[str] = field(default_factory=list)

    @property
    def window_months(self) -> float | None:
        if self.first_bar is None or self.last_bar is None:
            return None
        span_days = (self.last_bar - self.first_bar).total_seconds() / 86_400.0
        return span_days / DAYS_PER_MONTH

    def summary(self) -> str:
        label = "ADMITTED" if self.passed else "ADMISSION-FAILED"
        months = self.window_months
        months_str = f"{months:.2f}mo" if months is not None else "n/a"
        detail = "; ".join(self.reasons) if self.reasons else "ok"
        return (
            f"{label} {self.symbol}/{self.timeframe}: bars={self.bar_count} "
            f"window={months_str} ({detail})"
        )


# ── Pure rule evaluation (unit-testable, no DB) ───────────────────────────────


def evaluate_rules(
    timeframe: str,
    bar_count: int,
    window_months: float | None = None,
) -> tuple[bool, list[str]]:
    """Evaluate the admission rules for one combo. Returns (passed, reasons).

    Passes if ``bar_count >= MIN_BARS[timeframe]`` OR
    ``window_months >= MIN_WINDOW_MONTHS``. Unknown timeframes fail closed.
    """
    minimum = MIN_BARS.get(timeframe)
    if minimum is None:
        return False, [
            f"unknown timeframe {timeframe!r} (allowed: {sorted(MIN_BARS)})"
        ]

    reasons: list[str] = []
    count_ok = bar_count >= minimum
    months_ok = window_months is not None and window_months >= MIN_WINDOW_MONTHS

    if not count_ok:
        reasons.append(
            f"bar_count {bar_count} < {minimum} minimum for {timeframe}"
        )
    if not months_ok:
        if window_months is None:
            reasons.append(
                f"window span unavailable (< {MIN_WINDOW_MONTHS:g} months required)"
            )
        else:
            reasons.append(
                f"window span {window_months:.2f}mo < {MIN_WINDOW_MONTHS:g}mo"
            )
    return (count_ok or months_ok), reasons


# ── DB-backed helpers (same DSN resolution as the backfill) ───────────────────


def fetch_depth(conn, symbol: str, timeframe: str) -> tuple[int, datetime | None, datetime | None]:
    """Return (bar_count, first_open_time, last_open_time) for one combo."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT COUNT(*), MIN(open_time), MAX(open_time)
            FROM market_bars
            WHERE symbol = %s AND timeframe = %s AND broker = %s
            """,
            (symbol, timeframe, BROKER),
        )
        count, first, last = cur.fetchone()
    return int(count), first, last


def check_admission(conn, symbol: str, timeframe: str) -> AdmissionStatus:
    """Check one (symbol, timeframe) against the rules using live DB depth."""
    count, first, last = fetch_depth(conn, symbol, timeframe)
    months: float | None = None
    if first is not None and last is not None:
        months = (last - first).total_seconds() / 86_400.0 / DAYS_PER_MONTH
    passed, reasons = evaluate_rules(timeframe, count, months)
    return AdmissionStatus(
        symbol=symbol,
        timeframe=timeframe,
        bar_count=count,
        first_bar=_aware(first),
        last_bar=_aware(last),
        passed=passed,
        reasons=reasons,
    )


def assert_admitted(conn, symbol: str, timeframe: str) -> AdmissionStatus:
    """Fail-loud gate for the fan-out runner: raises DataDepthError if not admitted."""
    status = check_admission(conn, symbol, timeframe)
    if not status.passed:
        raise DataDepthError(status.summary())
    return status


def admission_report(
    conn,
    symbols: Iterable[str],
    timeframes: Iterable[str],
) -> dict[str, AdmissionStatus]:
    """Build a full {\"SYM/TF\": status} report for the requested grid."""
    report: dict[str, AdmissionStatus] = {}
    for symbol in symbols:
        for timeframe in timeframes:
            report[f"{symbol}/{timeframe}"] = check_admission(conn, symbol, timeframe)
    return report


def _aware(ts: datetime | None) -> datetime | None:
    """Normalize DB timestamps to tz-aware UTC (timestamptz may come naive)."""
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts
