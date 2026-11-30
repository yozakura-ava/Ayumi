"""Card cbdfbcad — warm-up seed parity across market-closure seams.

The parity check must compare the seed's last bar against the most recent
bar slot the venue SHOULD have closed (schedule-aware walk over holidays +
weekend from the shared ``market_hours`` module, plus the symbol session
break), not against wall clock. Fail-safe: a genuine mid-week hole on OPEN
slots still aborts with :class:`ParityError`.

Fixtures are synthetic timestamp sets only — no duckdb, no engine, no
network, and never the real snapshot store.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from adapters.ctrader import market_hours, warmup_seed


def _ts(dt: datetime) -> int:
    return int(dt.timestamp())


def _row(ts: int) -> tuple[int, float, float, float, float, float]:
    return (ts, 1.0, 1.0, 1.0, 1.0, 0.0)


def _bars_between(start: datetime, end_excl: datetime, minutes: int):
    cur = start
    while cur < end_excl:
        yield _row(_ts(cur))
        cur += timedelta(minutes=minutes)


# Friday 2026-11-27: market closes Fri 22:00 UTC. Last M5 bar of the week
# starts 21:15 and completes 21:20 (bar labelled by open ts 21:15; the
# parity tail convention here uses completed-bar open stamps).
FRI_LAST = datetime(2026, 11, 27, 21, 20, 0, tzinfo=timezone.utc)
# Sunday 2026-11-29 restart at 22:53 UTC (journal case), market open since
# Sun 21:00 UTC (winter schedule; 2026-11-29 is inside EST week but this
# module uses the UTC constants on main).
SUN_RESTART = datetime(2026, 11, 29, 22, 53, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_holiday_calendar(monkeypatch):
    monkeypatch.delenv(market_hours.ENV_HOLIDAY_CALENDAR, raising=False)
    market_hours.reset_holiday_cache()
    yield
    market_hours.reset_holiday_cache()


def test_friday_close_to_sunday_open_seam_seeds():
    """Journal case: Friday-close history + Sunday restart -> parity passes."""
    rows = list(_bars_between(FRI_LAST - timedelta(hours=2), FRI_LAST + timedelta(minutes=5), 5))
    prep = warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=SUN_RESTART, symbol="GBPUSD")
    assert prep.last_ts == _ts(FRI_LAST)


def test_monday_morning_restart_after_weekend_seam_seeds():
    """Monday-Asia restart (the common planned-cutover case) also seeds."""
    rows = list(_bars_between(FRI_LAST - timedelta(minutes=30), FRI_LAST + timedelta(minutes=5), 5))
    monday = datetime(2026, 11, 30, 7, 3, 0, tzinfo=timezone.utc)
    prep = warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=monday, symbol="EURUSD")
    assert prep.last_ts == _ts(FRI_LAST)


def test_holiday_gap_seeds_when_calendar_declares_the_closure(monkeypatch, tmp_path):
    """Full-day holiday declared in the shared calendar -> seeds across it."""
    import json

    cal = tmp_path / "holidays.json"
    cal.write_text(json.dumps([{"date": "2026-12-25", "note": "synthetic test holiday"}]))
    monkeypatch.setenv(market_hours.ENV_HOLIDAY_CALENDAR, str(cal))
    market_hours.reset_holiday_cache()
    # Calendar closes all of Fri Dec 25; venue's last bars are Thu 24th late
    # evening (Thu is open under the calendar model). Restart on the holiday.
    thu_last = datetime(2026, 12, 24, 23, 55, 0, tzinfo=timezone.utc)
    rows = list(_bars_between(thu_last - timedelta(hours=2), thu_last + timedelta(minutes=5), 5))
    restart = datetime(2026, 12, 25, 14, 2, 0, tzinfo=timezone.utc)
    prep = warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=restart, symbol="GBPUSD")
    assert prep.last_ts == _ts(thu_last)


def test_midweek_hole_still_aborts():
    """Fail-safe: a genuine gap between OPEN slots is still a parity FAIL."""
    # Restart Wed 2026-11-25 14:02; history ends Tue 18:20 — multi-hour hole
    # on open market slots.
    tue_last = datetime(2026, 11, 24, 18, 20, 0, tzinfo=timezone.utc)
    rows = list(_bars_between(tue_last - timedelta(minutes=30), tue_last + timedelta(minutes=5), 5))
    wed = datetime(2026, 11, 25, 14, 2, 0, tzinfo=timezone.utc)
    with pytest.raises(warmup_seed.ParityError):
        warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=wed, symbol="GBPUSD")


def test_xauusd_daily_break_walk_keeps_parity():
    """XAUUSD's 21:00-22:00 UTC break is walked over, not a parity failure."""
    # Restart right after the break: period_start 22:00, naive expected bar
    # 21:55 sits inside the break; last real bar completes 21:00.
    xau_last = datetime(2026, 11, 25, 21, 0, 0, tzinfo=timezone.utc)
    rows = list(_bars_between(xau_last - timedelta(minutes=30), xau_last + timedelta(minutes=5), 5))
    restart = datetime(2026, 11, 25, 22, 2, 0, tzinfo=timezone.utc)
    prep = warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=restart, symbol="XAUUSD")
    assert prep.last_ts == _ts(xau_last)


def test_normal_midweek_continuity_unchanged():
    """No closure involved: parity semantics identical to pre-card behavior."""
    restart = datetime(2026, 11, 25, 14, 2, 0, tzinfo=timezone.utc)
    period_start = _ts(restart) // 300 * 300
    good_last = period_start - 300
    rows = [_row(good_last - 600), _row(good_last - 300), _row(good_last)]
    prep = warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=restart, symbol="GBPUSD")
    assert prep.last_ts == good_last
    # One missing bar beyond tolerance -> still aborts (hole on OPEN slots,
    # last kept bar three periods back).
    rows = [_row(good_last - 900), _row(good_last - 600)]
    with pytest.raises(warmup_seed.ParityError):
        warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=restart, symbol="GBPUSD")


def test_holiday_calendar_bad_json_fails_loud_empty(monkeypatch, tmp_path, caplog):
    """Unreadable calendar -> loud ERROR log + empty set (fail-safe)."""
    import json

    cal = tmp_path / "bad.json"
    cal.write_text("{not json")
    monkeypatch.setenv(market_hours.ENV_HOLIDAY_CALENDAR, str(cal))
    market_hours.reset_holiday_cache()
    with caplog.at_level("ERROR", logger="ayumi.market_hours"):
        assert market_hours.holiday_closures() == frozenset()
    assert "unreadable" in caplog.text
