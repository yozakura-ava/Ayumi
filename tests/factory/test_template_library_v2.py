"""Template library v2 — confirmation/trend-aware families (card 741308db).

Per-family signal-logic tests (fire + confirmation-suppression), the
six-feature emission contract, grid-v3 math (56 candidates / 280 trials,
new families on H1+M15 only), and the runner's feature plumbing into
trial rows.  All strategies are backtest-only factory code — no
live-trading surface is touched.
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

import run_fanout  # noqa: E402
from backtest.types import Bar, MarketState, determine_session  # noqa: E402

from forex_bot.factory.templates.catalog import (  # noqa: E402
    FAMILY_GRIDS,
    build_candidate_catalog,
)
from forex_bot.factory.templates.indicators import (  # noqa: E402
    FEATURE_KEYS,
    compute_feature_vector,
)
from forex_bot.factory.templates.indicators import (
    mfi as mfi_fn,
)

V2_FAMILIES = (
    "killzone_trend_grid_v2",
    "rsi_momentum_grid_v2",
    "mfi_confirmation_grid_v2",
    "bollinger_meanrev_grid_v2",
    "bollinger_squeeze_grid_v2",
)


# ---------------------------------------------------------------------------
# Synthetic bar helpers
# ---------------------------------------------------------------------------


def _bar(minute_of_day: int, close: float, spread: float = 0.5,
         volume: float = 100.0, day_offset: int = 0) -> Bar:
    """One M15 bar at London-hours time (deterministic)."""
    t = (datetime(2026, 1, 5, tzinfo=timezone.utc)
         + timedelta(days=day_offset, minutes=minute_of_day))
    o = close - spread / 2.0
    return Bar(time=t, open=o, high=max(o, close) + spread / 2.0,
               low=min(o, close) - spread / 2.0, close=close, volume=volume)


def _series(closes: list[float], minute_start: int = 8 * 60,
            spread: float = 0.5, volume: float = 100.0) -> list[Bar]:
    """Bars one M15 step apart; each close taken verbatim."""
    return [
        _bar(minute_start + 15 * i, c, spread=spread, volume=volume)
        for i, c in enumerate(closes)
    ]


def _assert_features(sig) -> None:
    assert set(sig.features.keys()) == set(FEATURE_KEYS)
    for k, v in sig.features.items():
        assert isinstance(v, float) and math.isfinite(v), (k, v)


# ---------------------------------------------------------------------------
# Grid v3 math (AC3)
# ---------------------------------------------------------------------------


def test_v3_grid_counts_band_and_trials() -> None:
    catalog = build_candidate_catalog()
    math_ = catalog["grid_math"]
    assert catalog["version"] == "template_grid_v3"
    lo, hi = math_["candidate_count_band"]
    assert lo <= math_["candidate_count"] <= hi
    assert math_["candidate_count"] == 56  # 31 v1-family + 25 v2-family
    assert math_["total_trials"] == math_["candidate_count"] * 5 == 280
    assert math_["distinct_config_count"] == math_["candidate_count"]
    assert math_["duplicate_configs_dropped"] == 0


def test_v2_families_are_h1_m15_only() -> None:
    for fid in V2_FAMILIES:
        assert FAMILY_GRIDS[fid].timeframes == ("H1", "M15"), fid
    catalog = build_candidate_catalog()
    for row in catalog["candidates"]:
        if row["family"] in V2_FAMILIES:
            assert row["timeframe"] in ("H1", "M15"), row["candidate_id"]
    math_ = catalog["grid_math"]
    assert math_["candidates_per_family"]["killzone_trend_grid_v2"] == 5
    assert math_["candidates_per_family"]["rsi_momentum_grid_v2"] == 5
    assert math_["candidates_per_family"]["mfi_confirmation_grid_v2"] == 5
    assert math_["candidates_per_family"]["bollinger_meanrev_grid_v2"] == 5
    assert math_["candidates_per_family"]["bollinger_squeeze_grid_v2"] == 5
    # v1 families unchanged
    assert math_["candidates_per_family"]["srmr_plus_grid_v1"] == 7
    assert math_["candidates_per_family"]["killzone_momentum_grid_v1"] == 7
    assert math_["candidates_per_family"]["donchian_breakout_grid_v1"] == 17


def test_v3_manifest_unique_and_committed() -> None:
    catalog = build_candidate_catalog()
    ids = [r["candidate_id"] for r in catalog["candidates"]]
    assert len(ids) == len(set(ids))
    committed = (REPO / "data" / "factory" / "template_grid_v3.json").read_text()
    fresh = json.dumps(catalog, indent=2, sort_keys=False) + "\n"
    assert committed == fresh


# ---------------------------------------------------------------------------
# Family (a): trend-aligned killzone momentum
# ---------------------------------------------------------------------------


def _uptrend_bars(n: int = 150, base: float = 2500.0, step: float = 0.5) -> list[Bar]:
    return _series([base + step * i for i in range(n)])


def test_killzone_trend_fires_with_trend_in_killzone() -> None:
    template = FAMILY_GRIDS["killzone_trend_grid_v2"].template_factory()
    strat = template.build_strategy({"htf_ema_period": 30}, "XAUUSD")
    # 144 bars x 15 min from 08:00 UTC: the final bar lands in-session —
    # the series spans 1.5 days, so anchor the LAST bar's session explicitly
    # (the runner passes determine_session per bar; the test mirrors that).
    bars = _uptrend_bars(144)
    sig = strat.evaluate(MarketState(bars=bars, current_session=determine_session(bars[-1].time)))
    assert sig is not None, "uptrend + killzone-session bars should fire long"
    assert str(sig.direction).endswith("long")
    _assert_features(sig)
    assert sig.features["htf_trend_score"] == 1.0
    assert sig.features["killzone_flag"] == 1.0


def test_killzone_trend_suppressed_against_trend() -> None:
    template = FAMILY_GRIDS["killzone_trend_grid_v2"].template_factory()
    strat = template.build_strategy({"htf_ema_period": 30}, "XAUUSD")
    # Falling trend, then a counter-trend POP above the prior 8-bar high.
    closes = [2560.0 - 0.5 * i for i in range(150)]
    closes[-1] = closes[0] + 2.0  # counter-trend breakout attempt
    assert strat.evaluate(MarketState(bars=_series(closes))) is None


def test_killzone_trend_quiet_outside_killzones() -> None:
    template = FAMILY_GRIDS["killzone_trend_grid_v2"].template_factory()
    strat = template.build_strategy({"htf_ema_period": 30}, "XAUUSD")
    bars = _series([2500.0 + 0.5 * i for i in range(150)], minute_start=22 * 60)  # OUTSIDE
    assert strat.evaluate(MarketState(bars=bars)) is None


# ---------------------------------------------------------------------------
# Family (b): RSI-confirmed momentum
# ---------------------------------------------------------------------------


def _rsi_band_bars(n: int = 60, base: float = 2500.0) -> list[Bar]:
    """Uptrend with a dip every 5th bar -> RSI in the (60, 75) band."""
    closes = []
    c = base
    for i in range(n):
        c += base * 0 + (1.0 if i % 5 == 4 else 0.5) * (1 if i % 5 != 4 else -1)
        closes.append(c)
    closes.append(max(closes) + 1.0)  # breakout bar
    return _series(closes)


def test_rsi_momentum_fires_when_confirmed() -> None:
    template = FAMILY_GRIDS["rsi_momentum_grid_v2"].template_factory()
    strat = template.build_strategy({"rsi_long_floor": 55.0}, "XAUUSD")
    sig = strat.evaluate(MarketState(bars=_rsi_band_bars()))
    assert sig is not None, f"expected confirmed-momentum long; features would be {sig}"
    assert str(sig.direction).endswith("long")
    _assert_features(sig)
    assert 55.0 <= sig.features["rsi"] <= 75.0


def test_rsi_momentum_suppressed_when_overbought() -> None:
    template = FAMILY_GRIDS["rsi_momentum_grid_v2"].template_factory()
    strat = template.build_strategy({"rsi_long_floor": 50.0}, "XAUUSD")
    closes = [2500.0 + 1.0 * i for i in range(60)]  # monotone -> RSI ~100
    closes.append(closes[-1] + 1.0)
    assert strat.evaluate(MarketState(bars=_series(closes))) is None


# ---------------------------------------------------------------------------
# Family (c): MFI-confirmed momentum
# ---------------------------------------------------------------------------


def test_mfi_confirmation_fires_on_real_volume() -> None:
    template = FAMILY_GRIDS["mfi_confirmation_grid_v2"].template_factory()
    strat = template.build_strategy({"mfi_threshold": 60.0}, "XAUUSD")
    # 3 up bars then 1 down bar, real volume -> MFI ~75 (>= 60, <= 80).
    closes = [2500.0]
    for i in range(1, 60):
        closes.append(closes[-1] + (0.5 if i % 4 else -0.5))
    closes.append(max(closes) + 1.0)
    sig = strat.evaluate(MarketState(bars=_series(closes, volume=100.0)))
    assert sig is not None
    assert str(sig.direction).endswith("long")
    _assert_features(sig)
    assert 60.0 <= sig.features["mfi"] <= 80.0


def test_mfi_zero_volume_fallback_is_documented_and_finite() -> None:
    closes = []
    c = 2500.0
    for i in range(1, 40):
        c += 1.0 if i % 4 else -0.25
        closes.append(c)
    bars = _series(closes, volume=0.0)
    value = mfi_fn(bars, 14)
    assert value is not None and math.isfinite(value)
    assert value > 50.0  # net-up flows dominate the range-weighted proxy
    feats = compute_feature_vector(bars, __import__(
        "backtest.types", fromlist=["SessionType"]).SessionType.LONDON)
    assert feats["mfi"] == pytest_approx(value)


def pytest_approx(value: float, digits: int = 6) -> float:
    return round(value, digits)


# ---------------------------------------------------------------------------
# Family (d): Bollinger mean-reversion
# ---------------------------------------------------------------------------


def test_bollinger_meanrev_fades_lower_band_pierce() -> None:
    template = FAMILY_GRIDS["bollinger_meanrev_grid_v2"].template_factory()
    strat = template.build_strategy({"bb_std": 2.5}, "XAUUSD")
    closes = [2500.0 + (0.2 if i % 2 else -0.2) for i in range(60)]
    closes += [2480.0, 2460.0, 2440.0, 2420.0, 2400.0, 2410.0]
    sig = strat.evaluate(MarketState(bars=_series(closes)))
    assert sig is not None, "lower-band pierce + re-entry + RSI oversold should fire long"
    assert str(sig.direction).endswith("long")
    _assert_features(sig)
    assert sig.features["rsi"] <= 30.0


def test_bollinger_meanrev_needs_reentry_not_knife() -> None:
    template = FAMILY_GRIDS["bollinger_meanrev_grid_v2"].template_factory()
    strat = template.build_strategy({"bb_std": 2.5}, "XAUUSD")
    closes = [2500.0 + (0.2 if i % 2 else -0.2) for i in range(60)]
    closes += [2480.0, 2460.0, 2440.0, 2420.0, 2400.0, 2380.0]  # still below band
    assert strat.evaluate(MarketState(bars=_series(closes))) is None


# ---------------------------------------------------------------------------
# Family (e): Bollinger squeeze breakout
# ---------------------------------------------------------------------------


def test_bollinger_squeeze_fires_out_of_compression() -> None:
    template = FAMILY_GRIDS["bollinger_squeeze_grid_v2"].template_factory()
    strat = template.build_strategy({"bw_percentile": 15.0}, "XAUUSD")
    closes = [2500.0 + (1.0 if i % 2 else -1.0) for i in range(127)]  # wide
    closes += [2500.0 + (0.05 if i % 2 else -0.05) for i in range(14)]  # squeeze
    closes.append(2503.0)  # expansion bar breaks the prior 20-bar high
    bars = _series(closes)
    sig = strat.evaluate(MarketState(bars=bars))
    assert sig is not None, "post-squeeze breakout should fire long"
    assert str(sig.direction).endswith("long")
    _assert_features(sig)


def test_bollinger_squeeze_ignores_unsqueezed_breaks() -> None:
    template = FAMILY_GRIDS["bollinger_squeeze_grid_v2"].template_factory()
    strat = template.build_strategy({"bw_percentile": 15.0}, "XAUUSD")
    closes = [2500.0 + (1.0 if i % 2 else -1.0) for i in range(129)]
    closes.append(max(closes) + 1.0)  # breakout with NO compression
    assert strat.evaluate(MarketState(bars=_series(closes))) is None


# ---------------------------------------------------------------------------
# Feature-vector contract (AC2) — universal, via the runner fallback too
# ---------------------------------------------------------------------------


def test_compute_feature_vector_contract() -> None:
    bars = _uptrend_bars(140)
    from backtest.types import SessionType
    feats = compute_feature_vector(bars, SessionType.LONDON, tf_minutes=15, htf_period=50)
    assert set(feats.keys()) == set(FEATURE_KEYS)
    for v in feats.values():
        assert isinstance(v, float) and math.isfinite(v)
    assert feats["htf_trend_score"] in (-1.0, 0.0, 1.0)
    assert feats["killzone_flag"] in (0.0, 1.0)


def test_trial_row_carries_features_block() -> None:
    art = {
        "schema": "fanout_candidate_v1", "sprint": "s", "candidate_id": "c",
        "family": "f", "timeframe": "M15", "params": {}, "status": "completed",
        "git_tip": "t", "run_config_md5": "m",
        "walk_forward": {"go_nogo": True, "aggregated": {"mean_sharpe": 1.0},
                         "windows": [{"idx": 0, "trades": 1}]},
        "confidence_scores": {"n_signals_scored": 3},
        "confidence_features": {
            "producer": "test", "definition": list(FEATURE_KEYS),
            "n_signals_scored": 3, "n_signals_with_features": 3,
            "means": {k: 50.0 for k in FEATURE_KEYS},
        },
    }
    row = run_fanout._trial_row_from_artifact(art)
    assert row["features"]["n_signals"] == 3
    assert set(row["features"]["means"].keys()) == set(FEATURE_KEYS)


def test_trial_row_features_none_for_legacy_artifacts() -> None:
    art = {
        "schema": "fanout_candidate_v1", "sprint": "s", "candidate_id": "c",
        "family": "f", "timeframe": "M15", "params": {}, "status": "completed",
        "git_tip": "t", "run_config_md5": "m",
        "walk_forward": {"aggregated": {"mean_sharpe": 1.0}},
        "confidence_scores": {"n_signals_scored": 1},
    }
    assert run_fanout._trial_row_from_artifact(art)["features"] is None


# ---------------------------------------------------------------------------
# Bridge path — every v2 candidate builds; off-grid params rejected
# ---------------------------------------------------------------------------


def test_every_v2_candidate_builds_via_template() -> None:
    from forex_bot.factory.bridge import build_strategy_from_template
    catalog = build_candidate_catalog()
    built = 0
    for row in catalog["candidates"]:
        if row["family"] not in V2_FAMILIES:
            continue
        template = FAMILY_GRIDS[row["family"]].template_factory()
        strategy = build_strategy_from_template(template, row["params"], "XAUUSD")
        assert callable(strategy.evaluate), row["candidate_id"]
        built += 1
    assert built == 25


def test_v2_off_grid_param_rejected() -> None:
    import pytest

    from forex_bot.factory.bridge import BridgeError, build_strategy_from_template
    template = FAMILY_GRIDS["rsi_momentum_grid_v2"].template_factory()
    with pytest.raises(BridgeError, match="rejected params"):
        build_strategy_from_template(template, {"rsi_long_floor": 70.0}, "XAUUSD")
