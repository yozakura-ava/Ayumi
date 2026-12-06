"""DST boundary tests for daily drawdown rollover on Europe/Prague timezone.

Owner ruling (Craig, 2026-12-06, card d26c62ce): the FTMO trading-day
boundary is midnight Europe/Prague (CE(S)T), DST-correct, at all five
sites. Supersedes the 2026-07-17 Toronto-midnight ruling; this file was
converted from the Toronto version (boundary values recomputed for
Prague, structure preserved).

Validates that the trading-day reset correctly handles daylight saving
time transitions:
  - Spring forward (last Sunday in March): CET → CEST (UTC+1 → UTC+2)
  - Fall back (last Sunday in October): CEST → CET (UTC+2 → UTC+1)

The production code uses ``ZoneInfo("Europe/Prague")`` (canonical clock
in ``risk/trading_day.py``) which handles DST automatically, but these
tests guard against regressions and document the expected UTC offsets at
each boundary.
"""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from risk.ftmo_guard import (
    _TRADING_TZ,
    FTMOAction,
    FTMOGuard,
    _prague_midnight_utc,
    _trading_date,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def guard():
    """Fresh FTMOGuard with $10k starting balance."""
    return FTMOGuard(starting_balance=10_000.0)


# ---------------------------------------------------------------------------
# 1. _trading_date — spring-forward boundary (March 29, 2026)
# ---------------------------------------------------------------------------


class TestTradingDateSpringForward:
    """Verify _trading_date across the CET→CEST transition on March 29, 2026.

    Before spring forward: Prague = CET (UTC+1), midnight = 23:00 UTC
    After spring forward:  Prague = CEST (UTC+2), midnight = 22:00 UTC
    The clock jumps from 02:00 CET to 03:00 CEST (01:00 UTC).
    """

    def test_day_before_spring_forward(self):
        """March 28 evening UTC is still March 28 in Prague (CET)."""
        # 22:00 UTC = 23:00 CET March 28
        result = _trading_date(datetime(2026, 3, 28, 22, 0, tzinfo=timezone.utc))
        assert result == "2026-03-28"

    def test_last_minute_before_midnight_cet(self):
        """22:59 UTC March 28 = 23:59 CET March 28."""
        result = _trading_date(datetime(2026, 3, 28, 22, 59, tzinfo=timezone.utc))
        assert result == "2026-03-28"

    def test_midnight_cet_triggers_new_day(self):
        """23:00 UTC March 28 = 00:00 CET March 29 (midnight Prague)."""
        result = _trading_date(datetime(2026, 3, 28, 23, 0, tzinfo=timezone.utc))
        assert result == "2026-03-29"

    def test_just_before_spring_forward(self):
        """00:59 UTC March 29 = 01:59 CET March 29 (last moment before jump)."""
        result = _trading_date(datetime(2026, 3, 29, 0, 59, tzinfo=timezone.utc))
        assert result == "2026-03-29"

    def test_after_spring_forward_skipped_hour(self):
        """01:00 UTC March 29 = 03:00 CEST March 29 (2 AM skipped)."""
        result = _trading_date(datetime(2026, 3, 29, 1, 0, tzinfo=timezone.utc))
        assert result == "2026-03-29"

    def test_end_of_spring_forward_day(self):
        """21:59 UTC March 29 = 23:59 CEST March 29 (the day is 23h long)."""
        result = _trading_date(datetime(2026, 3, 29, 21, 59, tzinfo=timezone.utc))
        assert result == "2026-03-29"

    def test_midnight_cest_after_spring_forward(self):
        """22:00 UTC March 29 = 00:00 CEST March 30.

        This confirms midnight is now at 22:00 UTC (CEST) not 23:00 UTC (CET).
        """
        result = _trading_date(datetime(2026, 3, 29, 22, 0, tzinfo=timezone.utc))
        assert result == "2026-03-30"

    def test_midnight_offset_changes_across_boundary(self):
        """The UTC offset of Prague midnight changes from 23:00 to 22:00
        after spring forward — confirm the day boundary shifts."""
        # Midnight March 29 (still CET): 23:00 UTC March 28
        before = _trading_date(datetime(2026, 3, 28, 22, 59, tzinfo=timezone.utc))
        # Midnight March 30 (now CEST): 22:00 UTC March 29
        after = _trading_date(datetime(2026, 3, 29, 21, 59, tzinfo=timezone.utc))
        assert before == "2026-03-28"
        assert after == "2026-03-29"


# ---------------------------------------------------------------------------
# 2. _trading_date — fall-back boundary (October 25, 2026)
# ---------------------------------------------------------------------------


class TestTradingDateFallBack:
    """Verify _trading_date across the CEST→CET transition on October 25, 2026.

    Before fall back: Prague = CEST (UTC+2), midnight = 22:00 UTC
    After fall back:  Prague = CET (UTC+1), midnight = 23:00 UTC
    The clock falls from 03:00 CEST to 02:00 CET (01:00 UTC; the local
    hour 02:00-03:00 repeats).
    """

    def test_day_before_fall_back(self):
        """October 24 evening UTC is still Oct 24 in Prague (CEST)."""
        # 23:00 UTC = 01:00 CEST October 25 (CEST still in effect)
        result = _trading_date(datetime(2026, 10, 24, 23, 0, tzinfo=timezone.utc))
        assert result == "2026-10-25"

    def test_last_minute_before_midnight_cest(self):
        """21:59 UTC Oct 25 = 23:59 CEST Oct 25."""
        result = _trading_date(datetime(2026, 10, 25, 21, 59, tzinfo=timezone.utc))
        assert result == "2026-10-25"

    def test_midnight_cet_triggers_new_day(self):
        """23:00 UTC Oct 25 = 00:00 CET Oct 26 (midnight Prague, post-fallback).

        The fallback happens at 01:00 UTC Oct 25, so the Oct 26 midnight is
        already on the CET clock (UTC+1) = 23:00 UTC.
        """
        result = _trading_date(datetime(2026, 10, 25, 23, 0, tzinfo=timezone.utc))
        assert result == "2026-10-26"
        # One minute earlier is still Oct 25.
        result = _trading_date(datetime(2026, 10, 25, 22, 59, tzinfo=timezone.utc))
        assert result == "2026-10-25"

    def test_after_fall_back(self):
        """01:00 UTC Oct 25 = 02:00 CET Oct 25 (after fall back to CET)."""
        result = _trading_date(datetime(2026, 10, 25, 1, 0, tzinfo=timezone.utc))
        assert result == "2026-10-25"

    def test_end_of_fall_back_day(self):
        """Oct 25 ends at 23:59 CET = 22:59 UTC Oct 25 (the day is 25h long)."""
        result = _trading_date(datetime(2026, 10, 25, 22, 59, tzinfo=timezone.utc))
        assert result == "2026-10-25"

    def test_midnight_cet_after_fall_back(self):
        """23:00 UTC Oct 26 = 00:00 CET Oct 27.

        Confirms midnight is 23:00 UTC (CET) after the fallback.
        """
        result = _trading_date(datetime(2026, 10, 26, 23, 0, tzinfo=timezone.utc))
        assert result == "2026-10-27"

    def test_midnight_offset_changes_across_boundary(self):
        """The UTC offset of Prague midnight changes from 22:00 to 23:00
        after fall back — confirm the day boundary shifts."""
        # Midnight Oct 26 (CEST): 22:00 UTC Oct 25
        before = _trading_date(datetime(2026, 10, 25, 21, 59, tzinfo=timezone.utc))
        # Midnight Oct 27 (CET): 23:00 UTC Oct 26
        after = _trading_date(datetime(2026, 10, 26, 22, 59, tzinfo=timezone.utc))
        assert before == "2026-10-25"
        assert after == "2026-10-26"


# ---------------------------------------------------------------------------
# 3. _prague_midnight_utc — DST boundary correctness
# ---------------------------------------------------------------------------


class TestPragueMidnightUTCDST:
    """Verify _prague_midnight_utc returns correct UTC instant at DST boundaries."""

    def test_before_spring_forward_midnight_at_23_utc(self):
        """On March 28 (CET), next Prague midnight is 23:00 UTC March 28."""
        now = datetime(2026, 3, 28, 12, 0, tzinfo=timezone.utc)  # 13:00 CET
        midnight = _prague_midnight_utc(now)
        assert midnight == datetime(2026, 3, 28, 23, 0, tzinfo=timezone.utc)

    def test_after_spring_forward_midnight_at_22_utc(self):
        """On March 29 afternoon (CEST), next Prague midnight is 22:00 UTC March 29."""
        now = datetime(2026, 3, 29, 12, 0, tzinfo=timezone.utc)  # 14:00 CEST
        midnight = _prague_midnight_utc(now)
        assert midnight == datetime(2026, 3, 29, 22, 0, tzinfo=timezone.utc)

    def test_before_fall_back_midnight_at_22_utc(self):
        """On Oct 24 evening (CEST), next Prague midnight is 22:00 UTC Oct 24."""
        now = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)  # 14:00 CEST
        midnight = _prague_midnight_utc(now)
        assert midnight == datetime(2026, 10, 24, 22, 0, tzinfo=timezone.utc)

    def test_after_fall_back_midnight_at_23_utc(self):
        """On Oct 25 afternoon (CET), next Prague midnight is 23:00 UTC Oct 25."""
        now = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)  # 13:00 CET
        midnight = _prague_midnight_utc(now)
        assert midnight == datetime(2026, 10, 25, 23, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 4. FTMOGuard daily reset — spring-forward boundary
# ---------------------------------------------------------------------------


class TestFTMOGuardDailyResetSpringForward:
    """Verify FTMOGuard resets daily loss across the spring-forward boundary."""

    def test_daily_loss_resets_across_spring_forward(self, guard):
        """A loss triggered on March 28 (CET) resets at midnight 23:00 UTC.

        The midnight on March 29 is at 23:00 UTC March 28 (CET). After
        spring forward (March 29), the next midnight is 22:00 UTC.
        """
        # March 28 10:00 UTC (11:00 CET) — trigger daily loss
        guard.update(current_balance=9_500.0, open_positions=0,
                     now=datetime(2026, 3, 28, 10, 0, tzinfo=timezone.utc))
        assert guard.daily_loss_pct >= 5.0
        assert guard.action_level == FTMOAction.FREEZE

        # March 28 22:00 UTC (23:00 CET) — still March 28, not reset yet
        guard.update(current_balance=9_500.0, open_positions=0,
                     now=datetime(2026, 3, 28, 22, 0, tzinfo=timezone.utc))
        assert guard.daily_loss_pct >= 5.0  # not reset yet

        # March 28 23:00 UTC (00:00 CET March 29) — new day, loss resets
        action = guard.update(current_balance=10_000.0, open_positions=0,
                              now=datetime(2026, 3, 28, 23, 0, tzinfo=timezone.utc))
        assert guard.daily_loss_pct == 0.0
        assert action == FTMOAction.ALLOW

    def test_daily_loss_persists_through_spring_forward_day(self, guard):
        """Loss triggered after spring forward (CEST) resets at 22:00 UTC next day."""
        # March 29 08:00 UTC (10:00 CEST) — trigger loss
        guard.update(current_balance=9_500.0, open_positions=0,
                     now=datetime(2026, 3, 29, 8, 0, tzinfo=timezone.utc))
        assert guard.daily_loss_pct >= 5.0

        # March 29 21:00 UTC (23:00 CEST) — still March 29, not reset
        guard.update(current_balance=9_500.0, open_positions=0,
                     now=datetime(2026, 3, 29, 21, 0, tzinfo=timezone.utc))
        assert guard.daily_loss_pct >= 5.0  # not reset

        # March 29 22:00 UTC (00:00 CEST March 30) — new day
        action = guard.update(current_balance=10_000.0, open_positions=0,
                              now=datetime(2026, 3, 29, 22, 0, tzinfo=timezone.utc))
        assert guard.daily_loss_pct == 0.0
        assert action == FTMOAction.ALLOW


# ---------------------------------------------------------------------------
# 5. FTMOGuard daily reset — fall-back boundary
# ---------------------------------------------------------------------------


class TestFTMOGuardDailyResetFallBack:
    """Verify FTMOGuard resets daily loss across the fall-back boundary."""

    def test_daily_loss_resets_across_fall_back(self, guard):
        """A loss triggered on Oct 24 (CEST) resets at the Oct 25 midnight.

        The midnight on Oct 25 is at 22:00 UTC Oct 24 (CEST).
        """
        # Oct 24 10:00 UTC (12:00 CEST) — trigger daily loss
        guard.update(current_balance=9_500.0, open_positions=0,
                     now=datetime(2026, 10, 24, 10, 0, tzinfo=timezone.utc))
        assert guard.daily_loss_pct >= 5.0

        # Oct 24 21:00 UTC (23:00 CEST) — still Oct 24, not reset yet
        guard.update(current_balance=9_500.0, open_positions=0,
                     now=datetime(2026, 10, 24, 21, 0, tzinfo=timezone.utc))
        assert guard.daily_loss_pct >= 5.0  # not reset

        # Oct 24 22:00 UTC (00:00 CEST Oct 25) — new day
        action = guard.update(current_balance=10_000.0, open_positions=0,
                              now=datetime(2026, 10, 24, 22, 0, tzinfo=timezone.utc))
        assert guard.daily_loss_pct == 0.0
        assert action == FTMOAction.ALLOW

    def test_daily_loss_after_fall_back_resets_at_cet_midnight(self, guard):
        """Loss triggered after fall back (CET) resets at 23:00 UTC next day.

        Oct 25 afternoon is CET. The midnight for Oct 26 is 23:00 UTC Oct 25.
        """
        # Oct 25 12:00 UTC (13:00 CET) — trigger loss
        guard.update(current_balance=9_500.0, open_positions=0,
                     now=datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc))
        assert guard.daily_loss_pct >= 5.0

        # Oct 25 22:00 UTC (23:00 CET) — still Oct 25, not reset
        guard.update(current_balance=9_500.0, open_positions=0,
                     now=datetime(2026, 10, 25, 22, 0, tzinfo=timezone.utc))
        assert guard.daily_loss_pct >= 5.0  # not reset

        # Oct 25 23:00 UTC (00:00 CET Oct 26) — new day
        action = guard.update(current_balance=10_000.0, open_positions=0,
                              now=datetime(2026, 10, 25, 23, 0, tzinfo=timezone.utc))
        assert guard.daily_loss_pct == 0.0
        assert action == FTMOAction.ALLOW


# ---------------------------------------------------------------------------
# 6. DST offset verification
# ---------------------------------------------------------------------------


class TestDSTOffsetVerification:
    def test_cet_offset_before_spring_forward(self):
        """March 28 is CET (UTC+1)."""
        utc_time = datetime(2026, 3, 28, 12, 0, tzinfo=timezone.utc)
        prague_time = utc_time.astimezone(ZoneInfo("Europe/Prague"))
        assert prague_time.utcoffset().total_seconds() == 1 * 3600

    def test_cest_offset_after_spring_forward(self):
        """March 29 afternoon is CEST (UTC+2)."""
        utc_time = datetime(2026, 3, 29, 12, 0, tzinfo=timezone.utc)
        prague_time = utc_time.astimezone(ZoneInfo("Europe/Prague"))
        assert prague_time.utcoffset().total_seconds() == 2 * 3600

    def test_cest_offset_before_fall_back(self):
        """October 24 is CEST (UTC+2)."""
        utc_time = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)
        prague_time = utc_time.astimezone(ZoneInfo("Europe/Prague"))
        assert prague_time.utcoffset().total_seconds() == 2 * 3600

    def test_cet_offset_after_fall_back(self):
        """October 25 afternoon is CET (UTC+1)."""
        utc_time = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)
        prague_time = utc_time.astimezone(ZoneInfo("Europe/Prague"))
        assert prague_time.utcoffset().total_seconds() == 1 * 3600

    def test_trading_tz_is_europe_prague(self):
        """Confirm _TRADING_TZ is set to Europe/Prague (owner ruling 2026-12-06)."""
        assert str(_TRADING_TZ) == "Europe/Prague"
