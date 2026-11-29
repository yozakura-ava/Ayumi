"""Wave-6 new-family templates — strategies, wave grid, hard guards.

Card 81c75486 (factory family-diversification wave 1).  Covers, per
family: signal shape on synthetic bars (fire + gate suppress), param
bounding (<= 3 tunable params), USDJPY pip governance through
``indicators.PIP_SIZES`` (lesson 412d4fa3, pinned), the session-field
gates (``MarketState.current_session``, harness card 73cd78cd), the
wave-6 catalog (30 candidates, deterministic, disjoint from every
existing family slug and the dead set), in-sample-only module sources,
and import-level guards that the pre-existing catalog sets are
untouched.  Backtest-only factory code.
"""

from __future__ import annotations

import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from backtest.types import Bar, MarketState, SessionType, determine_session

from forex_bot.factory.templates import (
    breakout_atr_confirm,
    donchian_trend_h1,
    meanrev_prev_day_range,
    meanrev_quiet_h1,
    momentum_roc_ma,
    pullback_htf,
    session_breakout_london,
    session_fade_ny,
)
from forex_bot.factory.templates.catalog import FAMILY_GRIDS
from forex_bot.factory.templates.catalog_wave5 import FAMILY_GRIDS_WAVE5
from forex_bot.factory.templates.catalog_wave6 import (
    DEAD_FAMILY_SLUGS,
    FAMILY_GRIDS_WAVE6,
    all_family_grids,
    build_wave6_catalog,
)
from forex_bot.factory.templates.indicators import FEATURE_KEYS, PIP_SIZES, ema_series
from forex_bot.factory.templates.strategies_v2 import V2Config

_EPOCH = datetime(2026, 1, 5, tzinfo=timezone.utc)  # a Monday
_GOLD = ("XAUUSD", 2400.0, 0.1)
_JPY = ("USDJPY", 150.0, 0.01)

#: The nine NEW wave-6 module basenames (source-level guards key off these).
WAVE6_MODULE_NAMES = frozenset(
    {
        "donchian_trend_h1.py",
        "session_breakout_london.py",
        "momentum_roc_ma.py",
        "pullback_htf.py",
        "meanrev_quiet_h1.py",
        "session_fade_ny.py",
        "breakout_atr_confirm.py",
        "meanrev_prev_day_range.py",
        "catalog_wave6.py",
    }
)


# ---------------------------------------------------------------------------
# Synthetic-bar helpers (all offsets are PIP-relative so every fixture runs
# unchanged at XAUUSD (pip 0.1) and USDJPY (pip 0.01) scale)
# ---------------------------------------------------------------------------


def _bar(minute: int, o: float, h: float, l: float, c: float) -> Bar:
    t = _EPOCH + timedelta(minutes=minute)
    return Bar(time=t, open=o, high=h, low=l, close=c, volume=100.0)


def _run(minute0: int, step_min: int, closes: list[float], pip: float,
         body: float = 3.0, wtop: float = 2.0, wbot: float = 4.0) -> list[Bar]:
    """One bar per close; o = c - body*pip, h = c + wtop*pip, l = c - wbot*pip."""
    return [
        _bar(minute0 + step_min * i, c - body * pip, c + wtop * pip,
             c - wbot * pip, c)
        for i, c in enumerate(closes)
    ]


def _flat(minute0: int, n: int, base: float, pip: float, step_min: int = 15) -> list[Bar]:
    """n flat bars: TR = 2 pips."""
    return _run(minute0, step_min, [base] * n, pip, body=0.0, wtop=1.0, wbot=1.0)


def _state(bars: list[Bar], session: SessionType | None = None) -> MarketState:
    """Harness convention (card 73cd78cd): session from the CURRENT bar."""
    return MarketState(
        bars=bars,
        current_session=session if session is not None else determine_session(bars[-1].time),
    )


def _assert_well_formed(sig, direction: str) -> None:  # noqa: ANN001
    assert sig is not None
    assert sig.direction.name == direction
    assert 0.0 < sig.confidence <= 1.0
    assert sig.rationale
    assert set(sig.features) == set(FEATURE_KEYS)
    e = sig.entry_price
    if direction == "LONG":
        assert sig.stop_loss < e < sig.take_profit_1 < sig.take_profit_2 < sig.take_profit_3
    else:
        assert sig.stop_loss > e > sig.take_profit_1 > sig.take_profit_2 > sig.take_profit_3


def _assert_sl_pips_routed(sig, state: MarketState, pair: str) -> None:  # noqa: ANN001
    """SL distance must equal the V2 formula evaluated at PIP_SIZES[pair].

    A hardcoded 0.0001 pip default (the 412d4fa3 defect class) makes the
    actual distance 10-100x off this expectation -> equality fails.
    """
    pip = PIP_SIZES[pair]
    sl_pips = min(max(state.atr * 1.5 / pip, 10.0), 30.0)
    expected = sl_pips * pip
    dist = abs(sig.entry_price - sig.stop_loss)
    assert dist == pytest.approx(expected, abs=1e-9)


# ---------------------------------------------------------------------------
# Per-family fixtures
# ---------------------------------------------------------------------------


def _donchian_fire_bars(pip: float, base: float) -> list[Bar]:
    closes = [base + 12 * pip * i for i in range(120)]
    bars = _run(0, 60, closes, pip, body=3.0, wtop=3.0, wbot=5.0)
    last = bars[-1]
    c = last.close + 40 * pip  # strong channel-high break
    bars.append(_bar(120 * 60, last.close - 3 * pip, c + 2 * pip,
                     last.close - 5 * pip, c))
    return bars


def _donchian_gate_bars(pip: float, base: float) -> list[Bar]:
    """Dip -> long flat base -> small pop above the flat range but below EMA50."""
    closes = [base + (800 - 10 * i) * pip for i in range(80)]  # steep fall to base
    closes += [base] * 60
    bars = _run(0, 60, closes, pip, body=0.0, wtop=1.0, wbot=1.0)
    c = base + 5 * pip
    bars.append(_bar(140 * 60, base + 3 * pip, base + 6 * pip, base + 2 * pip, c))
    return bars


def _london_bars(pip: float, base: float) -> list[Bar]:
    bars = _flat(0, 24, base, pip)                     # ASIAN 00:00-05:45
    bars += _flat(24 * 60, 8, base, pip)               # OUTSIDE 06:00-07:45
    bars += _flat(8 * 60, 4, base, pip)                # LONDON OR 08:00-08:45
    c = base + 9 * pip                                 # OR break 09:00
    bars.append(_bar(9 * 60, base + 1 * pip, base + 10 * pip,
                     base - 1 * pip, c))
    return bars


def _ny_fade_bars(pip: float, base: float) -> list[Bar]:
    bars = _flat(0, 24, base, pip)                     # ASIAN
    bars += _flat(8 * 60, 16, base, pip)               # LONDON 08:00-11:45
    bars += _flat(12 * 60, 3, base, pip)               # NY OR 12:00-12:30
    c = base + 45 * pip                                # extension 12:45
    bars.append(_bar(12 * 60 + 45, base + 1 * pip, base + 50 * pip,
                     base - 1 * pip, c))
    return bars


def _roc_closes(pip: float, base: float) -> list[float]:
    return [base + 18 * pip * i for i in range(60)]


def _pullback_bars(pip: float, base: float) -> list[Bar]:
    closes = [base + 8 * pip * i + 4 * pip * math.sin(i / 2) for i in range(70)]
    bars = _run(0, 60, closes, pip, body=2.0, wtop=2.0, wbot=3.0)
    minute = 70 * 60
    for _ in range(3):  # 3 consecutive closes below the fast EMA
        ema = ema_series([b.close for b in bars], 20)
        bars += _run(minute, 60, [ema[-1] - 5 * pip], pip,
                     body=1.0, wtop=1.0, wbot=2.0)
        minute += 60
    ema = ema_series([b.close for b in bars], 20)
    bars += _run(minute, 60, [ema[-1] + 3 * pip], pip,  # resumption close
                 body=1.0, wtop=1.0, wbot=2.0)
    return bars


def _quiet_bars(pip: float, base: float, noisy: bool = False,
                drop_pips: float = 18.0) -> list[Bar]:
    """45-79 noisy bars (TR ~21 pips), 34 quiet bars (TR ~3 pips), drop bar."""
    n_noisy = 79 if noisy else 45
    closes = [base + 10 * pip * (1 if i % 2 else -1) for i in range(n_noisy)]
    if not noisy:
        closes += [base + 1 * pip * (1 if i % 2 else -1) for i in range(34)]
    bars = _run(0, 60, closes, pip, body=0.0, wtop=1.0, wbot=1.0)
    minute = n_noisy * 60 + (34 * 60 if not noisy else 0)
    c = base - drop_pips * pip
    bars.append(_bar(minute, base - 1 * pip, base - drop_pips * pip + 1 * pip,
                     c - 1 * pip, c))
    return bars


def _bo_atr_bars(pip: float, base: float, expansion: bool = True) -> list[Bar]:
    closes = [base + 2 * pip * (1 if i % 2 else -1) for i in range(40)]
    bars = _run(0, 15, closes, pip, body=0.0, wtop=2.0, wbot=2.0)
    if expansion:
        c = base + 52 * pip
        bars.append(_bar(40 * 15, base + 1 * pip, c + 3 * pip, base, c))
    else:
        c = base + 7 * pip  # breaks the prior high with a TINY candle
        bars.append(_bar(40 * 15, c, c + 1 * pip, c - 1 * pip, c))
    return bars


def _prev_day_bars(pip: float, base: float, pierce: bool = True) -> tuple[list[Bar], float]:
    """Day 0 full session drifts up from base-60p; day 1 dips under its low."""
    day0 = [base - 60 * pip + (60 * pip / 95.0) * i + 1 * pip * math.sin(i / 5)
            for i in range(96)]
    bars = _run(0, 15, day0, pip, body=2.0, wtop=2.0, wbot=4.0)
    pd_low = min(b.low for b in bars)
    if pierce:
        dip_end = pd_low - 3 * pip
        day1 = [base - 20 * pip - ((base - 20 * pip) - dip_end) * (i / 12.0)
                for i in range(13)]
        closes = day1 + [pd_low + 10 * pip]
    else:
        closes = [pd_low + 30 * pip + 1 * pip * i for i in range(14)]
    bars += _run(1440, 15, closes, pip, body=1.0, wtop=2.0, wbot=3.0)
    return bars, pd_low


# ---------------------------------------------------------------------------
# 1. tf-donchian-h1
# ---------------------------------------------------------------------------


def test_tf_donchian_h1_fires_on_channel_break_with_ema_side() -> None:
    pair, base, pip = _GOLD
    tpl = donchian_trend_h1.DonchianTrendH1GridTemplate()
    strat = tpl.build_strategy(tpl.default_params(), pair)
    bars = _donchian_fire_bars(pip, base)
    sig = strat.evaluate(_state(bars))
    _assert_well_formed(sig, "LONG")
    _assert_sl_pips_routed(sig, _state(bars), pair)


def test_tf_donchian_h1_suppressed_when_break_opposes_ema_side() -> None:
    pair, base, pip = _GOLD
    strat = donchian_trend_h1.DonchianTrendH1Strategy(V2Config(symbol=pair))
    # Close pops above the flat-range high but stays BELOW the EMA -> no long.
    assert strat.evaluate(_state(_donchian_gate_bars(pip, base))) is None


def test_tf_donchian_h1_short_mirror_fires() -> None:
    pair, base, pip = _GOLD
    strat = donchian_trend_h1.DonchianTrendH1Strategy(V2Config(symbol=pair))
    bars = _donchian_fire_bars(pip, base)
    mirrored = [
        Bar(time=b.time, open=-b.open, high=-b.low, low=-b.high, close=-b.close,
            volume=b.volume)
        for b in bars
    ]
    sig = strat.evaluate(_state(mirrored))
    _assert_well_formed(sig, "SHORT")


# ---------------------------------------------------------------------------
# 2. session-london-bo
# ---------------------------------------------------------------------------


def test_london_bo_fires_on_opening_range_break() -> None:
    pair, base, pip = _GOLD
    tpl = session_breakout_london.LondonOpeningRangeGridTemplate()
    strat = tpl.build_strategy({"opening_range_bars": 3}, pair)
    bars = _london_bars(pip, base)
    sig = strat.evaluate(_state(bars))
    _assert_well_formed(sig, "LONG")
    _assert_sl_pips_routed(sig, _state(bars), pair)


def test_london_bo_suppressed_while_range_forming() -> None:
    pair, base, pip = _GOLD
    strat = session_breakout_london.LondonOpeningRangeBreakoutStrategy(
        V2Config(symbol=pair), opening_range_bars=3
    )
    bars = _london_bars(pip, base)[:35]  # ends 08:30 — OR still forming
    assert strat.evaluate(_state(bars)) is None


def test_london_bo_gate_reads_marketstate_session_field() -> None:
    pair, base, pip = _GOLD
    strat = session_breakout_london.LondonOpeningRangeBreakoutStrategy(
        V2Config(symbol=pair), opening_range_bars=3
    )
    bars = _london_bars(pip, base)
    # Bar timestamps say LONDON, but the FIELD says OUTSIDE -> must stand down.
    assert strat.evaluate(_state(bars, session=SessionType.OUTSIDE)) is None


def test_london_bo_usdjpy_min_sl_clamps_at_ten_pips() -> None:
    """Lesson 412d4fa3 pinned: USDJPY pip is 0.01, min SL = 10 pips = 0.10."""
    pair, base, pip = _JPY
    strat = session_breakout_london.LondonOpeningRangeBreakoutStrategy(
        V2Config(symbol=pair), opening_range_bars=3
    )
    bars = _london_bars(pip, base)
    state = _state(bars)
    sig = strat.evaluate(state)
    assert sig is not None
    dist = sig.entry_price - sig.stop_loss
    assert dist == pytest.approx(10 * PIP_SIZES["USDJPY"], abs=1e-12)  # 0.10
    assert abs(dist - 10 * 0.0001) > 0.05  # NOT the 0.0001-default defect


# ---------------------------------------------------------------------------
# 3. mom-roc-ma
# ---------------------------------------------------------------------------


def test_mom_roc_ma_fires_above_threshold_with_sma_side() -> None:
    pair, base, pip = _GOLD
    tpl = momentum_roc_ma.RocMaMomentumGridTemplate()
    strat = tpl.build_strategy(tpl.default_params(), pair)
    bars = _run(0, 60, _roc_closes(pip, base), pip, body=4.0, wtop=2.0, wbot=6.0)
    sig = strat.evaluate(_state(bars))
    _assert_well_formed(sig, "LONG")
    _assert_sl_pips_routed(sig, _state(bars), pair)


def test_mom_roc_ma_suppressed_below_threshold() -> None:
    pair, base, pip = _GOLD
    strat = momentum_roc_ma.RocMaMomentumStrategy(
        V2Config(symbol=pair), roc_threshold_pct=1.1
    )
    bars = _run(0, 60, _roc_closes(pip, base), pip, body=4.0, wtop=2.0, wbot=6.0)
    assert strat.evaluate(_state(bars)) is None


# ---------------------------------------------------------------------------
# 4. pullback-htf
# ---------------------------------------------------------------------------


def test_pullback_htf_fires_on_pullback_resumption_in_uptrend() -> None:
    pair, base, pip = _GOLD
    tpl = pullback_htf.HtfPullbackGridTemplate()
    strat = tpl.build_strategy(tpl.default_params(), pair)
    bars = _pullback_bars(pip, base)
    sig = strat.evaluate(_state(bars))
    _assert_well_formed(sig, "LONG")
    _assert_sl_pips_routed(sig, _state(bars), pair)


def test_pullback_htf_suppressed_when_run_shorter_than_axis() -> None:
    pair, base, pip = _GOLD
    strat = pullback_htf.HtfPullbackStrategy(
        V2Config(symbol=pair), pullback_bars=4
    )
    assert strat.evaluate(_state(_pullback_bars(pip, base))) is None


def test_pullback_htf_suppressed_without_htf_trend() -> None:
    pair, base, pip = _GOLD
    strat = pullback_htf.HtfPullbackStrategy(
        V2Config(symbol=pair), pullback_bars=2
    )
    closes = [base - 4 * pip * i + 3 * pip * math.sin(i / 3) for i in range(70)]
    bars = _run(0, 60, closes, pip, body=2.0, wtop=2.0, wbot=3.0)
    # Downtrend: no aligned HTF trend for a long; and no pullback shape either.
    assert strat.evaluate(_state(bars)) is None


# ---------------------------------------------------------------------------
# 5. mr-quiet-h1
# ---------------------------------------------------------------------------


def test_mr_quiet_h1_fires_on_zscore_extreme_in_quiet_regime() -> None:
    pair, base, pip = _GOLD
    tpl = meanrev_quiet_h1.QuietMeanRevH1GridTemplate()
    strat = tpl.build_strategy(tpl.default_params(), pair)
    bars = _quiet_bars(pip, base)
    sig = strat.evaluate(_state(bars))
    _assert_well_formed(sig, "LONG")
    _assert_sl_pips_routed(sig, _state(bars), pair)


def test_mr_quiet_h1_suppressed_when_regime_not_quiet() -> None:
    pair, base, pip = _GOLD
    strat = meanrev_quiet_h1.QuietMeanRevH1Strategy(
        V2Config(symbol=pair), z_entry=2.0
    )
    # All-noisy series with a deep drop: z passes, the ATR gate blocks.
    assert strat.evaluate(_state(_quiet_bars(pip, base, noisy=True,
                                             drop_pips=30.0))) is None


def test_mr_quiet_h1_suppressed_below_z_entry() -> None:
    pair, base, pip = _GOLD
    strat = meanrev_quiet_h1.QuietMeanRevH1Strategy(
        V2Config(symbol=pair), z_entry=99.0
    )
    assert strat.evaluate(_state(_quiet_bars(pip, base))) is None


# ---------------------------------------------------------------------------
# 6. session-ny-fade
# ---------------------------------------------------------------------------


def test_ny_fade_fades_extension_beyond_opening_range() -> None:
    pair, base, pip = _GOLD
    tpl = session_fade_ny.NyOpeningRangeFadeGridTemplate()
    strat = tpl.build_strategy(tpl.default_params(), pair)
    bars = _ny_fade_bars(pip, base)
    sig = strat.evaluate(_state(bars))
    _assert_well_formed(sig, "SHORT")
    _assert_sl_pips_routed(sig, _state(bars), pair)


def test_ny_fade_gate_reads_marketstate_session_field() -> None:
    pair, base, pip = _GOLD
    strat = session_fade_ny.NyOpeningRangeFadeStrategy(V2Config(symbol=pair))
    bars = _ny_fade_bars(pip, base)
    assert strat.evaluate(_state(bars, session=SessionType.OUTSIDE)) is None


def test_ny_fade_suppressed_below_extension_multiple() -> None:
    pair, base, pip = _GOLD
    strat = session_fade_ny.NyOpeningRangeFadeStrategy(
        V2Config(symbol=pair), fade_atr_multiple=99.0
    )
    assert strat.evaluate(_state(_ny_fade_bars(pip, base))) is None


# ---------------------------------------------------------------------------
# 7. bo-atr-confirm
# ---------------------------------------------------------------------------


def test_bo_atr_confirm_fires_on_break_with_expansion_candle() -> None:
    pair, base, pip = _GOLD
    tpl = breakout_atr_confirm.AtrConfirmedBreakoutGridTemplate()
    strat = tpl.build_strategy(tpl.default_params(), pair)
    bars = _bo_atr_bars(pip, base)
    sig = strat.evaluate(_state(bars))
    _assert_well_formed(sig, "LONG")
    _assert_sl_pips_routed(sig, _state(bars), pair)


def test_bo_atr_confirm_suppressed_without_expansion() -> None:
    pair, base, pip = _GOLD
    strat = breakout_atr_confirm.AtrConfirmedBreakoutStrategy(V2Config(symbol=pair))
    # Breaks the prior high with a tiny candle -> trigger without conviction.
    assert strat.evaluate(_state(_bo_atr_bars(pip, base, expansion=False))) is None


# ---------------------------------------------------------------------------
# 8. mr-prev-day-range
# ---------------------------------------------------------------------------


def test_prev_day_range_fires_on_failed_pierce() -> None:
    pair, base, pip = _GOLD
    tpl = meanrev_prev_day_range.PrevDayRangeMeanRevGridTemplate()
    strat = tpl.build_strategy(tpl.default_params(), pair)
    bars, pd_low = _prev_day_bars(pip, base)
    sig = strat.evaluate(_state(bars))
    _assert_well_formed(sig, "LONG")
    _assert_sl_pips_routed(sig, _state(bars), pair)
    # The recapture must clear prior-day low + buffer (default 8 pips).
    assert bars[-1].close > pd_low + 8.0 * PIP_SIZES[pair]


def test_prev_day_range_suppressed_by_wide_buffer() -> None:
    pair, base, pip = _GOLD
    strat = meanrev_prev_day_range.PrevDayRangeMeanRevStrategy(
        V2Config(symbol=pair), revert_buffer_pips=99.0
    )
    bars, _ = _prev_day_bars(pip, base)
    assert strat.evaluate(_state(bars)) is None


def test_prev_day_range_suppressed_without_pierce() -> None:
    pair, base, pip = _GOLD
    strat = meanrev_prev_day_range.PrevDayRangeMeanRevStrategy(V2Config(symbol=pair))
    bars, _ = _prev_day_bars(pip, base, pierce=False)
    assert strat.evaluate(_state(bars)) is None


# ---------------------------------------------------------------------------
# Pip governance — every family routes USDJPY through PIP_SIZES
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("module_name", "fixture"),
    [
        ("donchian_trend_h1", _donchian_fire_bars),
        ("session_breakout_london", _london_bars),
        ("momentum_roc_ma", lambda pip, base: _run(
            0, 60, _roc_closes(pip, base), pip, body=4.0, wtop=2.0, wbot=6.0)),
        ("pullback_htf", _pullback_bars),
        ("meanrev_quiet_h1", _quiet_bars),
        ("session_fade_ny", _ny_fade_bars),
        ("breakout_atr_confirm", _bo_atr_bars),
        ("meanrev_prev_day_range", lambda pip, base: _prev_day_bars(pip, base)[0]),
    ],
)
def test_usdjpy_pip_routing_per_family(module_name: str, fixture) -> None:
    """Each family's USDJPY SL distance matches the PIP_SIZES formula.

    USDJPY 0.01 (lesson 412d4fa3) — the 0.0001 default would make the
    actual stop 100x tighter than expected here.
    """
    pair, base, pip = _JPY
    # Build the family's template directly (clear + no import gymnastics).
    template = {
        "donchian_trend_h1": donchian_trend_h1.DonchianTrendH1GridTemplate,
        "session_breakout_london": session_breakout_london.LondonOpeningRangeGridTemplate,
        "momentum_roc_ma": momentum_roc_ma.RocMaMomentumGridTemplate,
        "pullback_htf": pullback_htf.HtfPullbackGridTemplate,
        "meanrev_quiet_h1": meanrev_quiet_h1.QuietMeanRevH1GridTemplate,
        "session_fade_ny": session_fade_ny.NyOpeningRangeFadeGridTemplate,
        "breakout_atr_confirm": breakout_atr_confirm.AtrConfirmedBreakoutGridTemplate,
        "meanrev_prev_day_range": meanrev_prev_day_range.PrevDayRangeMeanRevGridTemplate,
    }[module_name]()
    strat = template.build_strategy(template.default_params(), pair)
    bars = fixture(pip, base)
    state = _state(bars)
    sig = strat.evaluate(state)
    assert sig is not None, f"{module_name} USDJPY fixture must fire"
    _assert_sl_pips_routed(sig, state, pair)


def test_pip_sizes_table_intact() -> None:
    assert PIP_SIZES == {"XAUUSD": 0.1, "USDJPY": 0.01}


# ---------------------------------------------------------------------------
# Wave-6 catalog
# ---------------------------------------------------------------------------


def test_wave6_catalog_shape_and_determinism() -> None:
    c1 = build_wave6_catalog()
    c2 = build_wave6_catalog()
    assert c1 == c2
    assert c1["version"] == "template_grid_wave6_family_diversification_v1"
    assert c1["grid_math"]["candidate_count"] == len(c1["candidates"]) == 30
    slugs = {c["family_slug"] for c in c1["candidates"]}
    assert slugs == {
        "tf-donchian-h1", "session-london-bo", "mom-roc-ma", "pullback-htf",
        "mr-quiet-h1", "session-ny-fade", "bo-atr-confirm", "mr-prev-day-range",
    }
    assert c1["grid_math"]["candidates_per_family"] == {
        "tf_donchian_h1_grid_v6": 2,
        "session_london_bo_grid_v6": 3,
        "mom_roc_ma_grid_v6": 5,
        "pullback_htf_grid_v6": 5,
        "mr_quiet_h1_grid_v6": 2,
        "session_ny_fade_grid_v6": 3,
        "bo_atr_confirm_grid_v6": 5,
        "mr_prev_day_range_grid_v6": 5,
    }
    tfs = {c["timeframe"] for c in c1["candidates"]}
    assert tfs == {"H1", "M15"}  # no M5 rows emitted
    assert all(c["admission"]["gated"] is False for c in c1["candidates"])
    ids = [c["candidate_id"] for c in c1["candidates"]]
    assert len(ids) == len(set(ids))


def test_wave6_candidates_resolve_to_parameterized_strategies() -> None:
    catalog = build_wave6_catalog()
    for row in catalog["candidates"]:
        grid = FAMILY_GRIDS_WAVE6[row["family"]]
        template = grid.template_factory()
        strat = template.build_strategy(row["params"], catalog["symbol"])
        assert hasattr(strat, "evaluate") and hasattr(strat, "name")
        assert template.validate_params(row["params"]) == row["params"]
        assert set(row["params"]) == set(grid.axes)


def test_wave6_slugs_disjoint_from_existing_and_dead() -> None:
    existing_ids = set(FAMILY_GRIDS) | set(FAMILY_GRIDS_WAVE5)
    wave6_ids = set(FAMILY_GRIDS_WAVE6)
    assert not (wave6_ids & existing_ids)
    existing_slugs = {g.family_slug for g in FAMILY_GRIDS.values()} | {
        g.family_slug for g in FAMILY_GRIDS_WAVE5.values()
    }
    wave6_slugs = {g.family_slug for g in FAMILY_GRIDS_WAVE6.values()}
    assert not (wave6_slugs & existing_slugs)
    assert not (wave6_slugs & DEAD_FAMILY_SLUGS)


def test_merged_family_lookup_is_additive() -> None:
    # Card 2079fe09: wave-7 HTF-alignment families join the merge (card
    # 48006252 batch landing); the additive contract moves forward a wave.
    from forex_bot.factory.templates.catalog_wave7 import FAMILY_GRIDS_WAVE7

    merged = all_family_grids()
    assert merged == {
        **FAMILY_GRIDS, **FAMILY_GRIDS_WAVE5, **FAMILY_GRIDS_WAVE6, **FAMILY_GRIDS_WAVE7,
    }
    assert len(merged) == (
        len(FAMILY_GRIDS) + len(FAMILY_GRIDS_WAVE5) + 8 + len(FAMILY_GRIDS_WAVE7)
    )
    assert set(FAMILY_GRIDS_WAVE7) <= set(merged)


def test_preexisting_catalog_sets_untouched() -> None:
    """Import-level guard: existing catalogs register exactly their wave's
    families — no wave-6 leakage, no edits to prior registrations."""
    assert set(FAMILY_GRIDS) == {
        "srmr_plus_grid_v1",
        "killzone_momentum_grid_v1",
        "donchian_breakout_grid_v1",
        "killzone_trend_grid_v2",
        "rsi_momentum_grid_v2",
        "mfi_confirmation_grid_v2",
        "bollinger_meanrev_grid_v2",
        "bollinger_squeeze_grid_v2",
    }
    assert set(FAMILY_GRIDS_WAVE5) == {
        "killzone_adx_grid_v5",
        "donchian_rsi_grid_v5",
        "squeeze_volume_grid_v5",
    }


def test_wave6_param_bounding_three_max() -> None:
    for grid in FAMILY_GRIDS_WAVE6.values():
        template = grid.template_factory()
        assert 1 <= len(template.param_space) <= 3  # grid_math bounding rule
        for name, values in grid.axes.items():
            assert 2 <= len(values) <= 4, f"{name} axis size out of bounds"
        assert len(grid.axis_abbrevs) == len(grid.axes)
        assert grid.timeframes and set(grid.timeframes) <= {"H1", "M15", "M5"}


def test_new_modules_are_in_sample_only() -> None:
    """No wave-6 module source references the frozen evaluation windows."""
    templates_dir = Path(donchian_trend_h1.__file__).resolve().parent
    for name in WAVE6_MODULE_NAMES:
        source = (templates_dir / name).read_text(encoding="utf-8").lower()
        assert "oos" not in source, f"{name} references frozen windows"
        assert "holdout" not in source, f"{name} references frozen windows"


# -------------- consumer resolution (rin F1, round-2 wiring grant) --------------

_REPO = Path(__file__).resolve().parents[2]
for _p in (
    str(_REPO / "scripts" / "factory"),
    str(_REPO / "scripts"),
    str(_REPO / "src" / "forex_bot"),
    str(_REPO / "src"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import optuna_walkforward  # noqa: E402
import run_fanout  # noqa: E402


def test_consumers_resolve_every_wave6_family() -> None:
    """Both wave-grid consumers resolve EVERY wave-6 family id.

    Round-2 (rin F1): the wave-5 wiring precedent left both runners blind
    to wave-6 — run_fanout's FAMILY_GRIDS_ALL merged only
    canonical+wave-5 and optuna_walkforward resolved wave5's
    all_family_grids().  This is the test that would have caught it.
    """
    wave6_ids = set(FAMILY_GRIDS_WAVE6)
    assert len(wave6_ids) == 8, "wave-6 catalog must declare 8 families"

    # Additive wiring: every wave-6 id resolves in both consumers, and the
    # resolved surface is exactly the canonical+wave5+wave6 union (no
    # pre-existing family dropped, no id shadowed).
    union = set(all_family_grids())
    assert wave6_ids <= union
    assert set(run_fanout.FAMILY_GRIDS_ALL) == union
    assert set(optuna_walkforward.FAMILY_GRIDS_ALL) == union

    # Every wave-6 id resolves to a FamilyGrid with a real template factory
    # in both consumers (the exact lookup the runners perform).
    for fid in sorted(wave6_ids):
        assert run_fanout.FAMILY_GRIDS_ALL[fid].template_factory is not None
        assert (
            optuna_walkforward.FAMILY_GRIDS_ALL[fid].template_factory is not None
        )
