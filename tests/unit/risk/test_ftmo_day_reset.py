"""Canonical FTMO trading-day boundary tests (card d26c62ce).

Owner ruling (Craig, 2026-12-06): the FTMO trading day resets at MIDNIGHT
Europe/Prague (CE(S)T), DST-correct, at all five sites. This file pins:

1. The reset instant across BOTH DST changes (March CET→CEST, October
   CEST→CET) — a UTC-constant boundary cannot pass both.
2. A loss one minute before vs one minute after the reset is attributed
   to the correct trading day.
3. The boundary is canonical: every site consumes risk.trading_day.

DST reference points (Europe/Prague):
- Winter CET (UTC+1): midnight = 23:00 UTC.
- Summer CEST (UTC+2): midnight = 22:00 UTC.
- 2026-03-29: CET → CEST transition day (Sunday).
- 2026-10-25: CEST → CET transition day (Sunday).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from risk.trading_day import TRADING_DAY_TZ, next_day_reset_utc, trading_date

utc = timezone.utc


# ── 1. Reset instant across both DST changes ─────────────────────────────────


class TestResetInstantDST:
    def test_winter_midnight_is_23_00_utc(self):
        # 2026-12-05, CET (UTC+1): Prague midnight = 23:00 UTC on Dec 4.
        assert trading_date(datetime(2026, 12, 5, 0, 0, tzinfo=utc)) == "2026-12-05"
        assert trading_date(datetime(2026, 12, 4, 22, 59, tzinfo=utc)) == "2026-12-04"
        assert trading_date(datetime(2026, 12, 4, 23, 0, tzinfo=utc)) == "2026-12-05"

    def test_summer_midnight_is_22_00_utc(self):
        # 2026-07-05, CEST (UTC+2): Prague midnight = 22:00 UTC on July 4.
        assert trading_date(datetime(2026, 7, 5, 0, 0, tzinfo=utc)) == "2026-07-05"
        assert trading_date(datetime(2026, 7, 4, 21, 59, tzinfo=utc)) == "2026-07-04"
        assert trading_date(datetime(2026, 7, 4, 22, 0, tzinfo=utc)) == "2026-07-05"

    def test_spring_forward_transition_day(self):
        """2026-03-29 (Sun): CET→CEST. Midnight Prague on the 29th is
        2026-03-28 23:00 UTC (still CET, UTC+1); the day has 23 hours."""
        assert trading_date(datetime(2026, 3, 28, 22, 59, tzinfo=utc)) == "2026-03-28"
        assert trading_date(datetime(2026, 3, 28, 23, 0, tzinfo=utc)) == "2026-03-29"
        # End of the transition day: 2026-03-29 21:59 UTC = 22:59 CEST → 29th.
        assert trading_date(datetime(2026, 3, 29, 21, 59, tzinfo=utc)) == "2026-03-29"
        # Next midnight (CEST, UTC+2): 2026-03-29 22:00 UTC → 30th.
        assert trading_date(datetime(2026, 3, 29, 22, 0, tzinfo=utc)) == "2026-03-30"

    def test_fall_back_transition_day(self):
        """2026-10-25 (Sun): CEST→CET. Midnight Prague on the 25th is
        2026-10-24 22:00 UTC (CEST, UTC+2); the day has 25 hours."""
        assert trading_date(datetime(2026, 10, 24, 21, 59, tzinfo=utc)) == "2026-10-24"
        assert trading_date(datetime(2026, 10, 24, 22, 0, tzinfo=utc)) == "2026-10-25"
        # End of the transition day: 2026-10-25 22:59 UTC = 23:59 CET → 25th.
        assert trading_date(datetime(2026, 10, 25, 22, 59, tzinfo=utc)) == "2026-10-25"
        # Next midnight (CET, UTC+1): 2026-10-25 23:00 UTC → 26th.
        assert trading_date(datetime(2026, 10, 25, 23, 0, tzinfo=utc)) == "2026-10-26"

    def test_next_reset_utc_follows_dst(self):
        """The next-midnight helper returns 23:00 UTC before the spring
        transition and 22:00 UTC after it — DST-correct on both sides."""
        before = next_day_reset_utc(datetime(2026, 3, 28, 12, 0, tzinfo=utc))
        assert before == datetime(2026, 3, 28, 23, 0, tzinfo=utc)
        after = next_day_reset_utc(datetime(2026, 3, 29, 12, 0, tzinfo=utc))
        assert after == datetime(2026, 3, 29, 22, 0, tzinfo=utc)


# ── 2. Loss one minute before vs after the reset ─────────────────────────────


class TestLossAttributionAroundReset:
    def _guard(self):
        from unittest.mock import MagicMock

        from risk.ftmo_guard import FTMOGuard

        return FTMOGuard(kill_switch=MagicMock(), starting_balance=10000.0)

    def test_loss_before_reset_belongs_to_old_day(self):
        """A loss at 22:59 UTC on 2026-12-04 (23:59 Prague, Dec 4) is
        attributed to Dec 4 — the last minute of that trading day."""
        guard = self._guard()
        just_before = datetime(2026, 12, 4, 22, 59, tzinfo=utc)
        guard.update(current_balance=9500.0, open_positions=0, now=just_before)
        assert guard.daily_loss_pct > 0.0
        assert guard._state.daily_loss_date == "2026-12-04"

    def test_loss_after_reset_belongs_to_new_day(self):
        """A loss at 23:01 UTC on 2026-12-04 (00:01 Prague, Dec 5) is
        attributed to Dec 5 — the first minute of the new trading day, and
        the previous day's loss does not count against it."""
        guard = self._guard()
        # Loss inside the OLD day, one minute before the reset.
        just_before = datetime(2026, 12, 4, 22, 59, tzinfo=utc)
        guard.update(current_balance=9500.0, open_positions=0, now=just_before)
        assert guard.daily_loss_pct > 0.0
        # Loss inside the NEW day, one minute after the reset.
        just_after = datetime(2026, 12, 4, 23, 1, tzinfo=utc)
        action = guard.update(current_balance=10000.0, open_positions=0, now=just_after)
        assert guard._state.daily_loss_date == "2026-12-05"
        # Daily budget reset: the old day's 5% loss no longer counts.
        assert guard.daily_loss_pct == 0.0
        assert action.value == "allow"

    def test_ame_risk_attributes_around_reset(self):
        """Same one-minute attribution through ame_risk.trading_date."""
        from forex_bot.ame_risk import trading_date as ame_trading_date

        assert ame_trading_date(datetime(2026, 12, 4, 22, 59, tzinfo=utc)) == "2026-12-04"
        assert ame_trading_date(datetime(2026, 12, 4, 23, 0, tzinfo=utc)) == "2026-12-05"
        assert ame_trading_date(datetime(2026, 12, 4, 23, 1, tzinfo=utc)) == "2026-12-05"


# ── 3. Canonical boundary consumed by all sites ──────────────────────────────


class TestCanonicalBoundary:
    def test_all_sites_share_the_prague_clock(self):
        import risk.ftmo_guard as fg
        from adapters.ctrader import risk_guard as rg

        import forex_bot.ame_risk as ame

        assert str(fg._TRADING_TZ) == "Europe/Prague"
        assert str(rg._TRADING_TZ) == "Europe/Prague"
        assert str(ame._TRADING_TZ) == "Europe/Prague"
        assert fg._trading_date is trading_date
        assert ame.trading_date(datetime(2026, 12, 5, 0, 0, tzinfo=utc)) == trading_date(
            datetime(2026, 12, 5, 0, 0, tzinfo=utc)
        )

    def test_guard_reset_utc_helper_is_prague_midnight(self):
        from risk.ftmo_guard import _prague_midnight_utc

        got = _prague_midnight_utc(datetime(2026, 12, 4, 12, 0, tzinfo=utc))
        assert got == datetime(2026, 12, 4, 23, 0, tzinfo=utc)

    def test_roster_status_day_label_is_prague_date(self):
        from datetime import date

        import importlib.util
        import pathlib
        import sys

        wt_root = pathlib.Path(__file__).resolve().parents[3]
        spec = importlib.util.spec_from_file_location(
            "demo_roster_status_under_test", wt_root / "scripts" / "demo_roster_status.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        assert str(mod._trading_tz()) == "Europe/Prague"
        # 23:00 UTC Dec 4 = midnight Prague Dec 5 — new trading day already.
        label = mod._trading_day_label("2026-12-04T23:00:00+00:00", mod._trading_tz())
        assert label == "2026-12-05"
        label_before = mod._trading_day_label("2026-12-04T22:59:00+00:00", mod._trading_tz())
        assert label_before == "2026-12-04"
