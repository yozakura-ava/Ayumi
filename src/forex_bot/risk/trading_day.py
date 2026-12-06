"""Canonical FTMO trading-day boundary.

Owner ruling (Craig, 2026-12-06, card d26c62ce): the FTMO trading-day
boundary is MIDNIGHT Europe/Prague (CE(S)T), DST-correct, at ALL sites.
This supersedes the internal 2026-07-17 Toronto-midnight ruling and the
17:00 Eastern rollover convention.

FTMO's published rule: "the MDL value is recalculated every day at
midnight CE(S)T based on the account balance" (ftmo.com trading
objectives; academy.ftmo.com maximum-daily-loss). Midnight CET = 23:00
UTC in winter, 22:00 UTC in summer — the ZoneInfo conversion below
handles both DST sides automatically.

This module is the SINGLE source of truth for the boundary clock:
ftmo_guard.py, sl_position_sizer.py, adapters/ctrader/risk_guard.py,
scripts/demo_roster_status.py, and ame_risk.py all import from here.
FTMO-locked parameters in ftmo_params.py are untouched — only the
boundary clock lives here.

First live day of the new boundary: recorded on the workboard card by
the merge owner (Ava) at sign-off time.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

#: The trading day rolls at midnight on this wall clock (CE(S)T).
TRADING_DAY_TZ = ZoneInfo("Europe/Prague")


def trading_date(now: datetime | None = None) -> str:
    """Return the current Europe/Prague trading date as ``YYYY-MM-DD``.

    The trading day is simply the Prague calendar date: losses between
    00:00 and 24:00 Prague time belong to that Prague date, and the daily
    budget resets when the Prague date changes.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    return now.astimezone(TRADING_DAY_TZ).strftime("%Y-%m-%d")


def next_day_reset_utc(now: datetime | None = None) -> datetime:
    """Return the NEXT Europe/Prague midnight as a UTC datetime.

    For an instant exactly at Prague midnight this returns the FOLLOWING
    midnight (the boundary instant itself belongs to the new day).
    """
    if now is None:
        now = datetime.now(timezone.utc)
    now_tz = now.astimezone(TRADING_DAY_TZ)
    next_midnight = (now_tz + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return next_midnight.astimezone(timezone.utc)
