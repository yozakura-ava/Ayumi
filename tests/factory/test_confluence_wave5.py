"""Wave-5 confluence families — strategies, wave grid, random search.

Covers: ADX indicator sanity, per-family fire/suppress signal logic,
the wave-5 catalog (15 candidates, deterministic), the merged family
lookup used by the runner/Optuna, and seeded random-search
reproducibility + schema.  Backtest-only factory code.
"""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "factory"
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))

import random_search  # noqa: E402
from backtest.types import Bar, MarketState  # noqa: E402

from forex_bot.factory.templates.catalog_wave5 import (  # noqa: E402
    FAMILY_GRIDS_WAVE5,
    all_family_grids,
    build_wave5_catalog,
)
from forex_bot.factory.templates.confluence_grids import (  # noqa: E402
    DonchianRsiGridTemplate,
    KillzoneAdxGridTemplate,
    SqueezeVolumeGridTemplate,
)
from forex_bot.factory.templates.indicators import adx  # noqa: E402
from forex_bot.factory.templates.strategies_confluence import (  # noqa: E402
    DonchianRsiRegimeStrategy,
    KillzoneAdxConfluenceStrategy,
    SqueezeVolumeConfluenceStrategy,
)
from forex_bot.factory.templates.strategies_v2 import V2Config  # noqa: E402


def _bar(minute_of_day: int, close: float, spread: float = 0.5,
         volume: float = 100.0, day_offset: int = 0) -> Bar:
    t = (datetime(2026, 1, 5, tzinfo=timezone.utc)
         + timedelta(days=day_offset, minutes=minute_of_day))
    o = close - spread / 2.0
    return Bar(time=t, open=o, high=max(o, close) + spread / 2.0,
               low=min(o, close) - spread / 2.0, close=close, volume=volume)


def _series(closes: list[float], minute_start: int = 8 * 60,
            spread: float = 0.5, volume: float = 100.0) -> list[Bar]:
    return [
        _bar(minute_start + 15 * i, c, spread=spread, volume=volume)
        for i, c in enumerate(closes)
    ]


# ---------------------------------------------------------------------------
# ADX indicator
# ---------------------------------------------------------------------------


def test_adx_warmup_and_trend_value() -> None:
    # Flat-ish bars -> low ADX; warmup (2*period) returns None before that.
    flat = _series([2400.0 + 0.01 * (i % 2) for i in range(120)])
    assert adx(flat[:20]) is None
    a_flat = adx(flat)
    assert a_flat is not None and 0.0 <= a_flat <= 100.0
    # Steady uptrend -> ADX near its high bound.
    trend = _series([2400.0 + 2.0 * i for i in range(120)])
    a_trend = adx(trend)
    assert a_trend is not None and a_trend > 40.0


# ---------------------------------------------------------------------------
# Strategy signal logic
# ---------------------------------------------------------------------------

_UP_THEN_BREAK = [2400.0 + 0.8 * math.sin(i / 2.5) + 0.15 * i for i in range(40)]


def _break_closes() -> list[float]:
    """Up-drift series, 2-bar pullback, then a close above the prior 15-bar high.

    The pullback keeps RSI in a realistic 40-80 regime so the RSI/MFI-gated
    families actually fire on this fixture.
    """
    base = _UP_THEN_BREAK[:-2]
    hi = max(base[-15:])
    return base + [base[-1] - 4.0, base[-1] - 3.0, hi + 5.0]


def _state(closes: list[float]) -> MarketState:
    bars = _series(closes)
    last = bars[-1]
    return MarketState(bars=bars, current_session=determine_session_safe(last))


def determine_session_safe(bar: Bar):
    from backtest.types import determine_session

    return determine_session(bar.time)


def test_killzone_adx_fires_on_break_in_trend() -> None:
    s = KillzoneAdxConfluenceStrategy(V2Config(), adx_threshold=20.0, breakout_lookback=10)
    closes = _break_closes()
    sig = s.evaluate(_state(closes))
    assert sig is not None and sig.direction.name == "LONG"
    assert "ADX" in sig.rationale


def test_killzone_adx_suppresses_low_adx() -> None:
    s = KillzoneAdxConfluenceStrategy(V2Config(), adx_threshold=95.0, breakout_lookback=10)
    closes = _break_closes()
    assert s.evaluate(_state(closes)) is None  # ADX can never exceed 95


def test_donchian_rsi_fires_and_respects_regime_floor() -> None:
    s = DonchianRsiRegimeStrategy(V2Config(), donchian_period=15, rsi_regime_floor=55.0)
    closes = _break_closes()
    sig = s.evaluate(_state(closes))
    assert sig is not None
    # Far-too-high floor suppresses the same breakout.
    s_hi = DonchianRsiRegimeStrategy(V2Config(), donchian_period=15, rsi_regime_floor=99.0)
    assert s_hi.evaluate(_state(closes)) is None


def test_squeeze_volume_fires_with_flow() -> None:
    s = SqueezeVolumeConfluenceStrategy(
        V2Config(), bw_percentile=90.0, mfi_floor=50.0, squeeze_lookback=15,
        breakout_lookback=12,
    )
    closes = _break_closes()
    sig = s.evaluate(_state(closes))
    assert sig is not None
    # Demand extreme inflow -> suppressed.
    s_hi = SqueezeVolumeConfluenceStrategy(
        V2Config(), bw_percentile=90.0, mfi_floor=99.0, squeeze_lookback=15,
        breakout_lookback=12,
    )
    assert s_hi.evaluate(_state(closes)) is None


# ---------------------------------------------------------------------------
# Wave-5 catalog + merged lookup
# ---------------------------------------------------------------------------


def test_wave5_catalog_shape_and_determinism() -> None:
    c1 = build_wave5_catalog()
    c2 = build_wave5_catalog()
    assert c1 == c2
    assert c1["grid_math"]["candidate_count"] == len(c1["candidates"]) == 15
    assert c1["version"] == "template_grid_wave5_confluence_v1"
    slugs = {c["family_slug"] for c in c1["candidates"]}
    assert slugs == {"kz-adx", "dc-rsi", "sq-vol"}
    tfs = {c["timeframe"] for c in c1["candidates"]}
    assert tfs == {"M15", "M5"}
    ids = [c["candidate_id"] for c in c1["candidates"]]
    assert len(ids) == len(set(ids))


def test_all_family_grids_merge_is_additive() -> None:
    from forex_bot.factory.templates.catalog import FAMILY_GRIDS

    merged = all_family_grids()
    assert set(FAMILY_GRIDS) < set(merged)
    assert set(FAMILY_GRIDS_WAVE5) <= set(merged)
    assert len(merged) == len(FAMILY_GRIDS) + len(FAMILY_GRIDS_WAVE5)


def test_wave5_templates_build_strategies() -> None:
    for tpl in (KillzoneAdxGridTemplate(), DonchianRsiGridTemplate(),
                SqueezeVolumeGridTemplate()):
        strat = tpl.build_strategy(tpl.default_params(), "XAUUSD")
        assert hasattr(strat, "evaluate") and hasattr(strat, "name")
        assert tpl.param_space and tpl.default_params()


# ---------------------------------------------------------------------------
# Random search
# ---------------------------------------------------------------------------


def test_random_search_reproducible_and_in_bounds() -> None:
    a = random_search.sample_candidates(10, seed=7)
    b = random_search.sample_candidates(10, seed=7)
    assert a == b
    other = random_search.sample_candidates(10, seed=8)
    assert a != other
    for c in a:
        grid = FAMILY_GRIDS_WAVE5[c["family"]]
        assert c["timeframe"] in grid.timeframes
        for axis, value in c["params"].items():
            lo, hi = random_search.RANDOM_AXES[axis]
            assert lo <= value <= hi
        # Continuity: sampled values land BETWEEN/BEYOND the coarse grid.
        coarse = grid.axes[axis]
        assert value not in coarse or len(coarse) == 1


def test_random_search_grid_file_schema(tmp_path: Path) -> None:
    out = tmp_path / "rs.json"
    rc = random_search.main(["--n", "6", "--seed", "11", "--out", str(out)])
    assert rc == 0
    catalog = json.loads(out.read_text())
    assert catalog["grid_math"]["candidate_count"] == 6
    assert catalog["grid_math"]["seed"] == 11
    assert len(catalog["candidates"]) == 6
    for c in catalog["candidates"]:
        assert {"candidate_id", "family", "timeframe", "params",
                "geometry", "anchor_strategy", "admission"} <= set(c)
