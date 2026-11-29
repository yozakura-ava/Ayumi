"""Targeted tests for scripts/validate_backtest_market_bars.py (card 96f2c700).

Covers the pure data-integrity-gate helpers only — no DB, no engine runs.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from validate_backtest_market_bars import (  # noqa: E402
    _classify_missing,
    _learn_systematic,
    integrity_gate,
)


def _bar(t):
    class B:
        time = t

    return B()


def _hourly(start: datetime, hours: int, skip=None):
    out = []
    for i in range(hours):
        t = start + timedelta(hours=i)
        if skip and skip(t):
            continue
        out.append(_bar(t))
    return out


class TestLearnSystematic:
    def test_weekday_daily_break_learned(self):
        # 10 weekdays, one missing open per day at 02:00 UTC (daily break).
        start = datetime(2026, 3, 9, 4)  # Monday 04:00
        times = []
        cur = start
        while len(times) < 60 * 24:  # ~8.5 weeks so every (weekday,hour) bucket has >=5 occurrences
            if cur.weekday() < 5 and cur.hour != 2:
                times.append(cur)
            cur += timedelta(hours=1)
        _hourly(times[0], 0)
        from validate_backtest_market_bars import _learn_systematic as learn

        systematic, holidays, cadence = learn([t for t in times])
        assert cadence == 1.0
        for wd in range(5):
            assert (wd, 2) in systematic

    def test_full_day_holiday_detected(self):
        # Dec 25 2025 fully missing (Friday) inside an otherwise dense series.
        start = datetime(2025, 12, 20, 0)
        times = []
        cur = start
        while cur < datetime(2026, 1, 5, 0):
            if cur.weekday() >= 5 or (cur.date() == datetime(2025, 12, 25).date()):
                pass
            else:
                times.append(cur)
            cur += timedelta(hours=1)
        _, holidays, _ = _learn_systematic(times)
        assert datetime(2025, 12, 25).date() in holidays


class TestClassifyMissing:
    def test_weekend(self):
        sat = datetime(2026, 3, 14, 12)
        assert _classify_missing(sat, set(), set(), set()) == "weekend"

    def test_evening_close_band(self):
        t = datetime(2026, 6, 19, 21)  # Friday evening
        assert _classify_missing(t, set(), set(), set()) == "evening_close_band"

    def test_holiday_period_window(self):
        hols = {datetime(2026, 1, 1).date()}
        t = datetime(2025, 12, 30, 10)  # within +/-3d
        assert _classify_missing(t, set(), hols, {h + timedelta(days=o) for h in hols for o in range(-3, 4)}) == (
            "holiday_period"
        )

    def test_unexpected(self):
        t = datetime(2026, 3, 10, 10)  # Tuesday mid-session
        assert _classify_missing(t, set(), set(), set()) == "UNEXPECTED"


class TestIntegrityGate:
    def test_passes_on_clean_series(self):
        start = datetime(2026, 3, 9, 4)
        bars = [_bar(start + timedelta(hours=i)) for i in range(72)]
        gate = integrity_gate(bars, "H1")
        assert gate["passed"] is True

    def test_fails_on_multi_hour_hole(self):
        start = datetime(2026, 3, 9, 4)
        times = [start + timedelta(hours=i) for i in range(48)]
        # punch a 10-hour hole mid-series (Tuesday 10:00-19:59)
        keep = [t for t in times if not (t.day == 10 and 10 <= t.hour < 20)]
        bars = [_bar(t) for t in keep]
        gate = integrity_gate(bars, "H1")
        assert gate["passed"] is False
        assert gate["max_unexpected_cluster"] == 10
