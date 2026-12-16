"""Tests for the placement level library (card b66033b3).

Hand-built hourly series; every expected number is written next to its
assertion. Families: swing zones, prior-day high/low, Fibonacci, round numbers.
Look-ahead guard: levels at bar t are invariant to any bars at positions >= t.
"""

from __future__ import annotations

import math

import pandas as pd
import pytest

from placement import (
    ZONE_TOLERANCE,
    PlacementLevel,
    fibonacci_levels,
    prior_day_levels,
    round_numbers,
    swing_zones,
)

INDEX = pd.date_range("2026-12-14 00:00", periods=60, freq="h")


def _main_bars() -> pd.DataFrame:
    """60 hourly bars over three dates (12-14, 12-15, 12-16).

    Flat 100.0/99.0 with: swing low 98.0 @10, swing low 97.8 @20,
    swing high 101.0 @30, swing high 101.1 @40, lone swing low 96.0 @50.
    """
    highs = [100.0] * 60
    lows = [99.0] * 60
    lows[10] = 98.0
    lows[20] = 97.8
    highs[30] = 101.0
    highs[40] = 101.1
    lows[50] = 96.0
    return pd.DataFrame({"high": highs, "low": lows}, index=INDEX)


def _downswing_bars() -> pd.DataFrame:
    """30 hourly bars: swing high 102.0 @10, later swing low 98.0 @20."""
    idx = pd.date_range("2026-12-10 00:00", periods=30, freq="h")
    highs = [100.0] * 30
    lows = [99.0] * 30
    highs[10] = 102.0
    lows[20] = 98.0
    return pd.DataFrame({"high": highs, "low": lows}, index=idx)


class TestSwingZones:
    def test_support_and_resistance_zones(self):
        bars = _main_bars()
        levels = swing_zones(bars, 60)
        # Groups: lows [98.0@10, 97.8@20] (0.2/98.0 = 0.00204 < ZONE_TOLERANCE),
        # lone low 96.0@50 -> no zone; highs [101.0@30, 101.1@40] (0.1/101 = 0.00099).
        assert [lv.kind for lv in levels] == [
            "support_zone_top",
            "support_zone_bottom",
            "resistance_zone_top",
            "resistance_zone_bottom",
        ]
        assert levels[0].price == 98.0   # top = max member
        assert levels[1].price == 97.8   # bottom = min member
        assert levels[0].known_at == INDEX[25]  # latest member's known_at: label @20+5
        assert levels[1].known_at == INDEX[25]
        assert levels[2].price == 101.1
        assert levels[3].price == 101.0
        assert levels[2].known_at == INDEX[45]  # label @40+5
        assert levels[3].known_at == INDEX[45]
        assert 96.0 not in [lv.price for lv in levels]  # lone swing yields nothing

    def test_tolerance_boundary_groups(self):
        # Two swing lows 0.25% apart join; a third outside the band starts a
        # lone group and is dropped.
        idx = pd.date_range("2026-12-01 00:00", periods=40, freq="h")
        highs = [102.0] * 40
        lows = [101.0] * 40
        lows[5] = 100.0   # swing low @5
        lows[15] = 99.75  # 0.25/100.0 = exactly ZONE_TOLERANCE -> same group
        lows[30] = 99.0   # 1.0/100 = 0.01 > ZONE_TOLERANCE -> lone group
        bars = pd.DataFrame({"high": highs, "low": lows}, index=idx)
        levels = swing_zones(bars, 40)
        assert [lv.kind for lv in levels] == ["support_zone_top", "support_zone_bottom"]
        assert levels[0].price == 100.0
        assert levels[1].price == 99.75
        assert levels[0].known_at == idx[20]  # latest member @15+5

    def test_zone_tolerance_constant(self):
        assert ZONE_TOLERANCE == 0.0025


class TestPriorDayLevels:
    def test_prior_day_high_and_low(self):
        bars = _main_bars()
        levels = prior_day_levels(bars, 48)
        # Completed slice: bars 0..47. Current day = 12-15 (bar 47); prior = 12-14.
        # 12-14 highs: flat 100.0; lows: flat 99.0 with 98.0@10 and 97.8@20.
        assert [lv.kind for lv in levels] == ["prior_day_high", "prior_day_low"]
        assert levels[0].price == 100.0
        assert levels[1].price == 97.8
        assert levels[0].known_at == INDEX[23]  # 12-14 23:00, prior day's last bar
        assert levels[1].known_at == INDEX[23]

    def test_prior_day_moves_forward(self):
        bars = _main_bars()
        levels = prior_day_levels(bars, 60)
        # Current day = 12-16 (bar 59); prior = 12-15 (bars 24..47):
        # highs 100.0 except 101.0@30 and 101.1@40; lows flat 99.0.
        assert levels[0].price == 101.1
        assert levels[1].price == 99.0
        assert levels[0].known_at == INDEX[47]  # 12-15 23:00

    def test_single_date_gives_nothing(self):
        bars = _main_bars().iloc[:24]  # only 12-14
        assert prior_day_levels(bars, 24) == []


class TestFibonacciLevels:
    def test_up_swing(self):
        bars = _main_bars()
        levels = fibonacci_levels(bars, 40)
        # Confirmed at t=40: latest swing low 97.8@20, latest swing high 101.0@30
        # (the @40 high confirms only at t>=46). High later -> up-swing.
        # range = 3.2; retracement = 101.0 - 0.618*3.2 = 99.0224
        # extension  = 101.0 + 0.272*3.2 = 101.8704
        assert [lv.kind for lv in levels] == ["fib_retracement_618", "fib_extension_1272"]
        assert levels[0].price == pytest.approx(99.0224)
        assert levels[1].price == pytest.approx(101.8704)
        assert levels[0].known_at == INDEX[35]  # later swing's known_at: label @30+5
        assert levels[1].known_at == INDEX[35]

    def test_down_swing(self):
        bars = _downswing_bars()
        levels = fibonacci_levels(bars, 26)
        # High 102.0@10 (known label 15), low 98.0@20 (known label 25) -> low later.
        # range = 4.0; retracement = 98.0 + 0.618*4.0 = 100.472
        # extension  = 98.0 - 0.272*4.0 = 96.912
        assert [lv.kind for lv in levels] == ["fib_retracement_618", "fib_extension_1272"]
        assert levels[0].price == pytest.approx(100.472)
        assert levels[1].price == pytest.approx(96.912)
        idx = bars.index
        assert levels[0].known_at == idx[25]
        assert levels[1].known_at == idx[25]

    def test_missing_one_swing_gives_nothing(self):
        # 20 flat bars with a single swing high @10 (102.0), no swing lows.
        idx = pd.date_range("2026-12-01 00:00", periods=20, freq="h")
        highs = [100.0] * 20
        lows = [99.0] * 20
        highs[10] = 102.0
        bars = pd.DataFrame({"high": highs, "low": lows}, index=idx)
        assert fibonacci_levels(bars, 16) == []

    def test_same_position_swings_give_nothing(self):
        # The same bar is both the only swing high and the only swing low.
        idx = pd.date_range("2026-12-01 00:00", periods=30, freq="h")
        highs = [100.0] * 30
        lows = [99.0] * 30
        highs[15] = 102.0
        lows[15] = 98.0
        bars = pd.DataFrame({"high": highs, "low": lows}, index=idx)
        assert fibonacci_levels(bars, 21) == []


class TestRoundNumbers:
    def test_plain_entry(self):
        levels = round_numbers(105.37, 0.5, INDEX[0])
        # floor(105.37/0.5) = 210 -> below 105.0, above 105.5
        assert [lv.kind for lv in levels] == ["round_number_above", "round_number_below"]
        assert levels[0].price == 105.5
        assert levels[1].price == 105.0
        assert levels[0].known_at == INDEX[0]

    def test_entry_exactly_on_a_multiple(self):
        levels = round_numbers(105.5, 0.5, INDEX[0])
        assert levels[0].price == 106.0  # neighbours, not the entry itself
        assert levels[1].price == 105.0

    def test_small_step_float_boundary(self):
        levels = round_numbers(0.25, 0.10, INDEX[0])
        # floor(0.25/0.10) = 2 -> 0.20 and 0.30 (exact values 0.2 and 0.3)
        assert levels[0].price == pytest.approx(0.30)
        assert levels[1].price == pytest.approx(0.20)

    def test_non_positive_step_raises(self):
        with pytest.raises(ValueError):
            round_numbers(105.0, 0.0, INDEX[0])
        with pytest.raises(ValueError):
            round_numbers(105.0, -0.5, INDEX[0])


class TestLookAheadGuard:
    def test_levels_invariant_to_future_bars(self):
        bars = _main_bars()
        for t in range(1, len(bars) + 1):
            full = (
                swing_zones(bars, t)
                + prior_day_levels(bars, t)
                + fibonacci_levels(bars, t)
            )
            mutated = bars.copy()
            # Arbitrary, per-t future values: zeros in high, far-out in low.
            mutated.iloc[t:, 0] = 0.0
            mutated.iloc[t:, 1] = 10000.0 + t
            guarded = (
                swing_zones(mutated, t)
                + prior_day_levels(mutated, t)
                + fibonacci_levels(mutated, t)
            )
            assert full == guarded, f"look-ahead at t={t}"
            # Labels-only mutation: known_at must come from labels at positions
            # < t, so shifting labels at positions >= t changes nothing.
            shifted = bars.copy()
            shifted.index = pd.DatetimeIndex(
                [ts + pd.Timedelta(days=365) if i >= t else ts
                 for i, ts in enumerate(shifted.index)]
            )
            relabeled = (
                swing_zones(shifted, t)
                + prior_day_levels(shifted, t)
                + fibonacci_levels(shifted, t)
            )
            assert full == relabeled, f"label look-ahead at t={t}"


class TestConfirmationTiming:
    def test_swing_needs_one_completed_bar_past_lookback(self):
        bars = _main_bars()
        # Swing low 97.8@20, lookback 5: absent at t=25, present at t=26.
        assert swing_zones(bars, 25) == []
        assert fibonacci_levels(bars, 25) == []
        zones = swing_zones(bars, 26)
        support = [lv for lv in zones if lv.kind == "support_zone_bottom"]
        assert support and support[0].price == 97.8
        assert support[0].known_at == INDEX[25]  # label at 20+5
        fib35 = fibonacci_levels(bars, 35)
        assert fib35 == []  # swing low @20 known, but no confirmed high+low pair yet:
        # the first swing high (@30) confirms only at t = 36.
        fib36 = fibonacci_levels(bars, 36)
        # Down-swing from high 101.0@30 (known label 35) and low 97.8@20:
        assert fib36 and fib36[0].known_at == INDEX[35]  # label at 30+5


class TestShortAndBadInput:
    def test_short_history_returns_empty(self):
        bars = _main_bars().iloc[:6]  # too few for any swing
        assert swing_zones(bars, 6) == []
        assert fibonacci_levels(bars, 6) == []
        assert prior_day_levels(bars, 6) == []  # all one date

    def test_t_out_of_range_raises(self):
        bars = _main_bars()
        for bad_t in (0, -1, len(bars) + 1):
            with pytest.raises(ValueError):
                swing_zones(bars, bad_t)
            with pytest.raises(ValueError):
                prior_day_levels(bars, bad_t)
            with pytest.raises(ValueError):
                fibonacci_levels(bars, bad_t)

    def test_placement_level_equality(self):
        a = PlacementLevel("prior_day_high", 100.0, INDEX[0])
        b = PlacementLevel("prior_day_high", 100.0, INDEX[0])
        c = PlacementLevel("prior_day_high", 101.0, INDEX[0])
        assert a == b and a != c
        assert math.isfinite(a.price)
