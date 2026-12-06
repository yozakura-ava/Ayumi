"""Unit tests for is_forex_market_closed() — NY-anchored market week.

Owner ruling (Craig 2026-12-06, card 3ba17325): the market week is anchored
on the America/New_York wall clock — Sunday open 17:00 NY, Friday close
17:00 NY, DST handled by tz-aware conversion, NO Monday close.

DST reference weeks:
- Summer (EDT, UTC-4): Fri 2026-07-10 close = 21:00 UTC; Sun 2026-07-12
  open = 21:00 UTC.
- Winter (EST, UTC-5): Fri 2026-12-11 close = 22:00 UTC; Sun 2026-12-13
  open = 22:00 UTC.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from adapters.ctrader.market_hours import is_forex_market_closed


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    """Helper: build a UTC datetime for a specific (Y, M, D, H, M, S)."""
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


# ── Summer (EDT): 17:00 NY = 21:00 UTC ────────────────────────────────────────
_SUM_FRI_205959 = _utc(2026, 7, 10, 20, 59, 59)  # last open second (Fri)
_SUM_FRI_210000 = _utc(2026, 7, 10, 21, 0, 0)  # first closed second (Fri)
_SUM_FRI_210001 = _utc(2026, 7, 10, 21, 0, 1)  # closed (Fri)
_WIN_FRI_220001 = _utc(2026, 12, 11, 22, 0, 1)  # closed (Fri)
_SUM_SUN_205959 = _utc(2026, 7, 12, 20, 59, 59)  # last closed second (Sun)
_SUM_SUN_210000 = _utc(2026, 7, 12, 21, 0, 0)  # first open second (Sun)

# ── Winter (EST): 17:00 NY = 22:00 UTC ────────────────────────────────────────
_WIN_FRI_215959 = _utc(2026, 12, 11, 21, 59, 59)  # last open second (Fri)
_WIN_FRI_220000 = _utc(2026, 12, 11, 22, 0, 0)  # first closed second (Fri)
_WIN_SUN_215959 = _utc(2026, 12, 13, 21, 59, 59)  # last closed second (Sun)
_WIN_SUN_220000 = _utc(2026, 12, 13, 22, 0, 0)  # first open second (Sun)


# ── OPEN cases ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "ts",
    [
        pytest.param(_utc(2026, 7, 6, 10, 0), id="mon_10_00_utc_summer_open"),
        pytest.param(_utc(2026, 12, 7, 10, 0), id="mon_10_00_utc_winter_open"),
        pytest.param(_SUM_FRI_205959, id="fri_20_59_59_edt_last_open_second"),
        pytest.param(_SUM_SUN_210000, id="sun_21_00_00_edt_exact_open"),
        pytest.param(_WIN_FRI_215959, id="fri_21_59_59_est_last_open_second"),
        pytest.param(_WIN_SUN_220000, id="sun_22_00_00_est_exact_open"),
        pytest.param(_utc(2026, 12, 13, 23, 0), id="sun_23_00_utc_winter_open"),
        pytest.param(_utc(2026, 12, 14, 0, 30), id="mon_00_30_utc_open_no_monday_close"),
        pytest.param(_utc(2026, 7, 13, 3, 0), id="mon_03_00_utc_open_no_monday_close"),
        pytest.param(_utc(2026, 12, 9, 12, 0), id="wed_midday_open"),
    ],
)
def test_market_open(ts: datetime) -> None:
    assert is_forex_market_closed(ts) is False, f"Expected OPEN at {ts.isoformat()} but got CLOSED"


# ── CLOSED cases ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "ts",
    [
        pytest.param(_SUM_FRI_210000, id="fri_21_00_00_edt_exact_close"),
        pytest.param(_SUM_FRI_210001, id="fri_21_00_01_edt_closed"),
        pytest.param(_WIN_FRI_220000, id="fri_22_00_00_est_exact_close"),
        pytest.param(_WIN_FRI_220001, id="fri_22_00_01_est_closed"),
        pytest.param(_utc(2026, 7, 11, 12, 0), id="sat_midday_summer_closed"),
        pytest.param(_utc(2026, 12, 12, 12, 0), id="sat_midday_winter_closed"),
        pytest.param(_utc(2026, 7, 11, 23, 59, 59), id="sat_last_second_closed"),
        pytest.param(_SUM_SUN_205959, id="sun_20_59_59_edt_last_closed_second"),
        pytest.param(_WIN_SUN_215959, id="sun_21_59_59_est_last_closed_second"),
        pytest.param(_utc(2026, 7, 12, 12, 0), id="sun_midday_edt_closed"),
        pytest.param(_utc(2026, 12, 13, 12, 0), id="sun_midday_est_closed"),
    ],
)
def test_market_closed(ts: datetime) -> None:
    assert is_forex_market_closed(ts) is True, f"Expected CLOSED at {ts.isoformat()} but got OPEN"


# ── DST is handled by the conversion, not by UTC constants ────────────────────
def test_dst_shift_moves_utc_boundary() -> None:
    """Same wall-clock boundary, different UTC hours across DST.

    Sunday 17:00 NY is 21:00 UTC in July (EDT) but 22:00 UTC in December
    (EST) — a UTC-constant predicate cannot satisfy both, so this pair
    pins the tz-aware conversion.
    """
    assert is_forex_market_closed(_utc(2026, 7, 12, 21, 0)) is False  # EDT open
    assert is_forex_market_closed(_utc(2026, 12, 13, 21, 0)) is True  # EST still closed


# ── Regression guard: no phantom Monday close ─────────────────────────────────
@pytest.mark.parametrize(
    "ts",
    [
        pytest.param(_utc(2026, 12, 7, 0, 0), id="mon_00_00_utc"),
        pytest.param(_utc(2026, 12, 7, 5, 0), id="mon_05_00_utc"),
        pytest.param(_utc(2026, 12, 7, 12, 0), id="mon_12_00_utc"),
        pytest.param(_utc(2026, 12, 7, 20, 59), id="mon_20_59_utc"),
    ],
)
def test_no_phantom_monday_close(ts: datetime) -> None:
    """Monday 00:00–20:59 UTC used to be incorrectly 'closed' — now open all day."""
    assert is_forex_market_closed(ts) is False


# ── Default-arg and naive-input handling ──────────────────────────────────────
def test_no_argument_uses_now() -> None:
    """Calling without an argument must not raise and must return a bool."""
    result = is_forex_market_closed()
    assert isinstance(result, bool)


def test_naive_input_treated_as_utc() -> None:
    naive = datetime(2026, 12, 13, 12, 0)  # no tzinfo
    assert is_forex_market_closed(naive) is True  # Sunday midday UTC
