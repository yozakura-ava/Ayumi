"""Market hours utility for forex trading.

Forex market is closed from Friday 22:00 UTC through Sunday 21:00 UTC.
During market close, the cTrader feed stops sending ticks, which would
otherwise trigger the heartbeat-based kill switch.

Use this to gate kill switch triggers and feed health checks.
"""

from __future__ import annotations

from datetime import datetime, timezone

# Single source of truth for forex market-close boundaries.
# Closed window: Friday 22:00 UTC (inclusive) through Sunday 21:00 UTC (exclusive).
# The previous implementation incorrectly kept the market closed through Monday
# 20:59 UTC, producing 24 phantom "closed" hours per weekend (Sun 21:00 UTC –
# Mon 20:59 UTC). It also closed 5 minutes early on Friday (21:55 instead of
# 22:00). Card: ee53643d (fix-weekend-market-closed).
_WEEKEND_CLOSE_HOUR_UTC = 22  # Friday on/after this hour → closed
_WEEKEND_OPEN_HOUR_UTC = 21  # Sunday before this hour → closed


def is_forex_market_closed(now: datetime | None = None) -> bool:
    """Return True if the forex market is currently closed.

    Forex hours: closes Friday 22:00 UTC, opens Sunday 21:00 UTC.

    Parameters
    ----------
    now:
        Optional UTC datetime to evaluate. Defaults to ``datetime.now(timezone.utc)``.
        Exposed for unit-test injection of boundary timestamps; production code
        should call without arguments.
    """
    if now is None:
        now = datetime.now(timezone.utc)

    weekday = now.weekday()  # Mon=0, Tue=1, ..., Fri=4, Sat=5, Sun=6
    hour = now.hour

    # Friday at or after 22:00 UTC → market closed for the weekend.
    if weekday == 4 and hour >= _WEEKEND_CLOSE_HOUR_UTC:
        return True
    # Saturday → market closed all day.
    if weekday == 5:
        return True
    # Sunday before 21:00 UTC → still closed (reopens exactly at 21:00).
    if weekday == 6 and hour < _WEEKEND_OPEN_HOUR_UTC:
        return True
    # All other times (Sun ≥21, Mon–Thu, Fri <22) → market open.
    return False


# ---------------------------------------------------------------------------
# Holiday closures (shared source of truth — card cbdfbcad).
#
# One calendar lives here; gap detection (card 82447cf3) and market-hours
# unification (card 3ba17325) extend/consume THIS module, never a second one.
# Closures are full-UTC-day market closures keyed by ISO date, loaded from an
# optional JSON file (env ``AYUMI_HOLIDAY_CALENDAR``): either a bare list of
# ISO dates or a list of {"date": ..., "note": ...} objects. Unknown or
# unparseable content fails LOUD (log + empty calendar), never silently.
# ---------------------------------------------------------------------------
ENV_HOLIDAY_CALENDAR = "AYUMI_HOLIDAY_CALENDAR"

_holiday_cache: dict[str, frozenset[str]] | None = None


def holiday_closures(env: dict | None = None) -> frozenset[str]:
    """Return the set of ISO dates (YYYY-MM-DD) with full-day closures.

    Reads ``AYUMI_HOLIDAY_CALENDAR`` (path to JSON). Empty/unset -> empty set.
    Bad path/JSON/schema -> log once and return empty (fail-safe: callers must
    not treat a missing calendar as "market open on a known holiday" for
    safety decisions; parity seeding is the current consumer and keeps its
    own one-interval tolerance).
    """
    import json
    import logging
    import os

    global _holiday_cache
    env_map = os.environ if env is None else env
    path = env_map.get(ENV_HOLIDAY_CALENDAR, "")
    if _holiday_cache is not None and _holiday_cache.get("path", "") == path:
        return _holiday_cache["dates"]
    dates: frozenset[str] = frozenset()
    if path:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            items = raw if isinstance(raw, list) else raw.get("closures", [])
            parsed = set()
            for item in items:
                iso = item["date"] if isinstance(item, dict) else item
                # round-trip validates the ISO shape
                datetime.strptime(iso, "%Y-%m-%d")
                parsed.add(iso)
            dates = frozenset(parsed)
        except Exception as exc:  # noqa: BLE001 - fail-safe loud, see docstring
            logging.getLogger("ayumi.market_hours").error(
                "holiday calendar %r unreadable (%s) — treating as empty", path, exc
            )
            dates = frozenset()
    _holiday_cache = {"path": path, "dates": dates}
    return dates


def reset_holiday_cache() -> None:
    """Test seam: drop the memoized calendar so env changes take effect."""
    global _holiday_cache
    _holiday_cache = None


def is_slot_closed(ts: int) -> bool:
    """True when the bar slot starting at epoch ``ts`` sits inside a closure.

    Closure sources: full-day holiday calendar (UTC date of the slot start)
    and the forex weekend (shared ``is_forex_market_closed``). Per-symbol
    intra-day session breaks stay with the caller (warmup_seed), which knows
    the symbol-specific break table.
    """
    iso = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    if iso in holiday_closures():
        return True
    return is_forex_market_closed(datetime.fromtimestamp(ts, tz=timezone.utc))
