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

Full-window experiment override (card aa278334, M5 pre-flight, I-13)
-------------------------------------------------------------------
The bar-count floors are a cheap PROXY for the real requirement -- time
depth (``MIN_WINDOW_MONTHS``).  The cap existed so production fan-out
walks never silently trained on a statistically thin window: below
~8,000 H1 bars the walk-forward windows shrink enough that regime-shift
signals drown in sampling noise.  But experiments that need to separate
SAMPLING BIAS from REGIME SHIFT must walk the FULL in-sample window,
whatever its bar count.

For those runs :func:`evaluate_rules` (and the DB-backed gates built on
it) accept an EXPLICIT per-call ``full_window=True`` override.  In that
mode the bar-count proxy is bypassed but the honest time-depth floor
(``MIN_WINDOW_MONTHS``) is RETAINED, and the bypass is LOUD: the
admission result carries a ``FULL-WINDOW-BYPASS`` statement (in
``reasons`` and in :attr:`AdmissionStatus.summary`) naming the bypassed
floor, so an experiment run can prove it walked the full window.  The
module-level ``MIN_BARS`` dict is BYTE-IDENTICAL to the production
values -- the override never mutates the engine defaults for the
live/paper lanes; it is a per-call, opt-in experiment surface only.
Unknown timeframes still FAIL CLOSED even with the override.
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

#: Marker prefix for the loud full-window bypass statement (card aa278334).
#: Appears in ``evaluate_rules`` reasons and ``AdmissionStatus.summary``
#: whenever the bar-count floor is bypassed by an explicit experiment
#: override, so a full-window walk is provable from the admission result.
FULL_WINDOW_BYPASS_PREFIX = "FULL-WINDOW-BYPASS"

#: Source card for the full-window experiment override (M5 pre-flight I-13).
FULL_WINDOW_SOURCE_CARD = "aa278334-c595-4c9f-9d03-9d8a4b7c659c"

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
    #: True when this evaluation ran with the explicit full-window
    #: experiment override (card aa278334) -- the bar-count floor was
    #: bypassed and a ``FULL-WINDOW-BYPASS`` statement is in ``reasons``.
    full_window: bool = False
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
    *,
    full_window: bool = False,
    min_bars: dict[str, int] | None = None,
) -> tuple[bool, list[str]]:
    """Evaluate the admission rules for one combo. Returns (passed, reasons).

    Passes if ``bar_count >= MIN_BARS[timeframe]`` OR
    ``window_months >= MIN_WINDOW_MONTHS``. Unknown timeframes fail closed.

    Full-window experiment override (card aa278334): with
    ``full_window=True`` the bar-count floor is bypassed (the cheap proxy)
    while the honest ``MIN_WINDOW_MONTHS`` time-depth floor is RETAINED --
    an experiment walk may span whatever bar count the full in-sample
    window holds, but it must still span >= 12 months of time. The bypass
    is LOUD: ``reasons`` (and the resulting status summary) carry a
    ``FULL_WINDOW_BYPASS`` statement naming the bypassed floor so
    experiment runs can prove a full-window walk. Unknown timeframes
    still FAIL CLOSED under the override. The default path is unchanged.

    ``min_bars`` lets a caller site evaluate against ITS OWN floor table
    (e.g. the derived-CSV ``catalog.ADMISSION_MIN_BARS`` incl. M30) with
    identical semantics -- one implementation, no site drift. It defaults
    to the module-level ``MIN_BARS`` engine table.
    """
    rules = MIN_BARS if min_bars is None else min_bars
    minimum = rules.get(timeframe)
    if minimum is None:
        return False, [
            f"unknown timeframe {timeframe!r} (allowed: {sorted(rules)})"
        ]

    if full_window:
        # Explicit experiment override (card aa278334): bypass the
        # bar-count proxy, keep the honest time-depth floor, be LOUD.
        months_ok = (
            window_months is not None and window_months >= MIN_WINDOW_MONTHS
        )
        reasons: list[str] = [
            (
                f"{FULL_WINDOW_BYPASS_PREFIX}: bar-count floor {minimum} "
                f"for {timeframe} bypassed by explicit full_window=True "
                f"(card {FULL_WINDOW_SOURCE_CARD}, sampling-bias vs "
                f"regime-shift separation); MIN_WINDOW_MONTHS="
                f"{MIN_WINDOW_MONTHS:g} time-depth floor retained"
            )
        ]
        if not months_ok:
            if window_months is None:
                reasons.append(
                    f"window span unavailable (< {MIN_WINDOW_MONTHS:g} months required)"
                )
            else:
                reasons.append(
                    f"window span {window_months:.2f}mo < {MIN_WINDOW_MONTHS:g}mo"
                )
        return months_ok, reasons

    reasons = []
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


def _is_duckdb_connection(conn) -> bool:
    """True for a duckdb connection (the market snapshot's own DB handle).

    The canonical admission surface is TimescaleDB (``market_bars``), but
    the RSI harness walks a duckdb SNAPSHOT of the market DB, whose table is
    ``bars`` with a different column surface.  The duckdb branch of
    :func:`fetch_depth` therefore queries the SAME logical relation name
    (``market_bars``) with duckdb parameter placeholders -- the caller
    (the RSI runner) exposes that relation as a view over the union of the
    frozen CSV history and the snapshot bars it actually walks.
    """
    return type(conn).__name__ == "DuckDBPyConnection"


def fetch_depth(conn, symbol: str, timeframe: str) -> tuple[int, datetime | None, datetime | None]:
    """Return (bar_count, first_open_time, last_open_time) for one combo."""
    if _is_duckdb_connection(conn):
        row = conn.execute(
            "SELECT COUNT(*), MIN(open_time), MAX(open_time) FROM market_bars "
            "WHERE symbol = ? AND timeframe = ? AND broker = ?",
            [symbol, timeframe, BROKER]).fetchone()
        count, first, last = row if row else (0, None, None)
        return int(count or 0), first, last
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


def check_admission(
    conn,
    symbol: str,
    timeframe: str,
    *,
    full_window: bool = False,
) -> AdmissionStatus:
    """Check one (symbol, timeframe) against the rules using live DB depth.

    With ``full_window=True`` (card aa278334) the bar-count floor is
    bypassed for this call only -- the MIN_WINDOW_MONTHS time floor is
    still enforced and the status records the loud FULL-WINDOW-BYPASS
    statement (see :func:`evaluate_rules`).
    """
    count, first, last = fetch_depth(conn, symbol, timeframe)
    months: float | None = None
    if first is not None and last is not None:
        months = (last - first).total_seconds() / 86_400.0 / DAYS_PER_MONTH
    passed, reasons = evaluate_rules(
        timeframe, count, months, full_window=full_window
    )
    return AdmissionStatus(
        symbol=symbol,
        timeframe=timeframe,
        bar_count=count,
        first_bar=_aware(first),
        last_bar=_aware(last),
        passed=passed,
        full_window=full_window,
        reasons=reasons,
    )


def assert_admitted(
    conn,
    symbol: str,
    timeframe: str,
    *,
    full_window: bool = False,
) -> AdmissionStatus:
    """Fail-loud gate for the fan-out runner: raises DataDepthError if not admitted.

    ``full_window=True`` is the explicit experiment override (card
    aa278334): bypass the bar-count floor, keep the time-depth floor,
    record the bypass statement in the returned status.
    """
    status = check_admission(
        conn, symbol, timeframe, full_window=full_window
    )
    if not status.passed:
        raise DataDepthError(status.summary())
    return status


def admission_report(
    conn,
    symbols: Iterable[str],
    timeframes: Iterable[str],
    *,
    full_window: bool = False,
) -> dict[str, AdmissionStatus]:
    """Build a full {\"SYM/TF\": status} report for the requested grid."""
    report: dict[str, AdmissionStatus] = {}
    # full_window=True (card 88900271) plumbs the explicit experiment
    # override into EVERY combo's check_admission call, so a report
    # requested for a full-window experiment is evaluated on the same terms
    # as a single-cell check (bypassed bar-count floor, retained
    # time-depth floor, LOUD FULL-WINDOW-BYPASS statement).  The default
    # path is unchanged.
    for symbol in symbols:
        for timeframe in timeframes:
            report[f"{symbol}/{timeframe}"] = check_admission(
                conn, symbol, timeframe, full_window=full_window
            )
    return report


def _aware(ts: datetime | None) -> datetime | None:
    """Normalize DB timestamps to tz-aware UTC (timestamptz may come naive)."""
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts
