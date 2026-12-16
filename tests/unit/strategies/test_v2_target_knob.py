"""Factory target knob — target = tp_rr x stop distance (card 12e49fc7).

Covers: default bit-identity (AC1), tp_rr scaling (AC2), the grid loaders'
tp_rr resolution and validation (AC3), the Scope-3 record keys written by
run_fanout (AC4), and the guard matrix for the 1x-dist defect (AC5).
All strategies exercised here are backtest-only factory code.
"""

from __future__ import annotations

import math
import sys
from typing import Any
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts" / "factory"
REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(SCRIPTS))

import pytest  # noqa: E402

import run_fanout  # noqa: E402
from backtest.fill_model import SlippageConfig  # noqa: E402
from backtest.types import Bar, MarketState, determine_session  # noqa: E402
from forex_bot.factory.templates import confluence_grids, confluence_htf_grids  # noqa: E402
from forex_bot.factory.templates.indicators import pip_size  # noqa: E402
from forex_bot.factory.templates.strategies_v2 import (  # noqa: E402
    RsiConfirmedMomentumStrategy,
    V2Config,
    resolve_tp_rr,
)

SYMBOL = "XAUUSD"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _bar(minute_of_day: int, close: float, tr: float = 0.5) -> Bar:
    # True range exactly ``tr``: o = close, high/low at +/- tr/2 (halves of
    # representable values keep high - low bit-exact).
    t = datetime(2026, 1, 5, tzinfo=timezone.utc) + timedelta(minutes=minute_of_day)
    return Bar(time=t, open=close, high=close + tr / 2.0,
               low=close - tr / 2.0, close=close, volume=100.0)


def _state(entry: float, atr: float) -> MarketState:
    bars = [_bar(15 * i, entry, tr=atr) for i in range(30)]
    return MarketState(bars=bars, current_session=determine_session(bars[-1].time))


def _signal(cfg: V2Config, direction: str, atr: float, entry: float = 2688.0):
    strat = RsiConfirmedMomentumStrategy(cfg)
    return strat._signal(_state(entry, atr), direction, 1.0, {}, "test")  # noqa: SLF001


def _expected_dist(cfg: V2Config, atr: float) -> float:
    """Independent re-computation of the stop distance (card 12e49fc7)."""
    pip = pip_size(cfg.symbol)
    sl_pips = min(
        max(atr * cfg.sl_atr_multiplier / pip, cfg.min_sl_pips),
        cfg.hard_cap_sl_pips,
    )
    return sl_pips * pip


# ---------------------------------------------------------------------------
# AC1 — default (tp_rr absent / 1.0) is bit-identical to today
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("atr", [0.5, 1.5])  # floor-clamped / inside clamp range
def test_ac1_default_geometry_unchanged(direction, atr):
    sig = _signal(V2Config(symbol=SYMBOL), direction, atr)
    entry = sig.entry_price
    dist = _expected_dist(V2Config(symbol=SYMBOL), atr)
    sign = 1.0 if direction == "long" else -1.0
    assert sig.stop_loss == entry - sign * dist
    assert sig.take_profit_1 == entry + sign * 1.0 * dist
    assert sig.take_profit_2 == entry + sign * 2.0 * dist
    assert sig.take_profit_3 == entry + sign * 3.0 * dist


@pytest.mark.parametrize("direction", ["long", "short"])
def test_ac1_tp_rr_explicit_one_is_default(direction):
    sig_a = _signal(V2Config(symbol=SYMBOL), direction, 1.5)
    sig_b = _signal(V2Config(symbol=SYMBOL, tp_rr=1.0), direction, 1.5)
    assert (sig_a.stop_loss, sig_a.take_profit_1, sig_a.take_profit_2, sig_a.take_profit_3) == (
        sig_b.stop_loss, sig_b.take_profit_1, sig_b.take_profit_2, sig_b.take_profit_3)


# ---------------------------------------------------------------------------
# AC2 — take_profit_1 = entry +/- tp_rr x stop distance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("atr", [1.5, 3.0])  # inside the clamp / at the hard cap
def test_ac2_tp_rr_scales_target(direction, atr):
    sig = _signal(V2Config(symbol=SYMBOL, tp_rr=1.5), direction, atr)
    entry = sig.entry_price
    assert abs(sig.take_profit_1 - entry) == pytest.approx(
        1.5 * abs(entry - sig.stop_loss), abs=1e-9)
    # tp2/tp3 and the stop are unchanged by the knob
    dist = _expected_dist(V2Config(symbol=SYMBOL, tp_rr=1.5), atr)
    sign = 1.0 if direction == "long" else -1.0
    assert sig.take_profit_2 == entry + sign * 2.0 * dist
    assert sig.take_profit_3 == entry + sign * 3.0 * dist


@pytest.mark.parametrize("direction", ["long", "short"])
def test_ac2_tp_rr_at_min_clamp(direction):
    # ATR below the 10-pip floor -> dist pinned at min_sl_pips
    atr = 0.5
    cfg = V2Config(symbol=SYMBOL, tp_rr=1.5)
    assert _expected_dist(cfg, atr) == cfg.min_sl_pips * pip_size(SYMBOL)
    sig = _signal(cfg, direction, atr)
    entry = sig.entry_price
    assert abs(sig.take_profit_1 - entry) == pytest.approx(
        1.5 * abs(entry - sig.stop_loss), abs=1e-9)


@pytest.mark.parametrize("direction", ["long", "short"])
def test_ac2_tp_rr_at_hard_cap_ceiling(direction):
    # ATR doubled above the 30-pip ceiling -> dist pinned at hard_cap_sl_pips
    atr = 400.0
    cfg = V2Config(symbol=SYMBOL, tp_rr=1.5)
    assert _expected_dist(cfg, atr) == cfg.hard_cap_sl_pips * pip_size(SYMBOL)
    sig = _signal(cfg, direction, atr)
    entry = sig.entry_price
    assert abs(sig.take_profit_1 - entry) == pytest.approx(
        1.5 * abs(entry - sig.stop_loss), abs=1e-9)


# ---------------------------------------------------------------------------
# AC3 — loaders resolve tp_rr > tp1_rr > 1.0 and validate
# ---------------------------------------------------------------------------


def _geom(**extra):
    base = {
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
    }
    base.update(extra)
    return base


@pytest.mark.parametrize("mod", [confluence_grids, confluence_htf_grids])
class TestLoaders:
    def test_tp1_rr_flows_through(self, mod):
        cfg = mod._v2config(SYMBOL, _geom(tp1_rr=1.5))
        assert cfg.tp_rr == 1.5

    def test_tp_rr_wins_over_tp1_rr(self, mod):
        cfg = mod._v2config(SYMBOL, _geom(tp_rr=2.0, tp1_rr=1.5))
        assert cfg.tp_rr == 2.0

    def test_neither_defaults_to_one(self, mod):
        cfg = mod._v2config(SYMBOL, _geom())
        assert cfg.tp_rr == 1.0

    @pytest.mark.parametrize("bad", [0, -1, "abc", float("nan")])
    def test_invalid_raises_naming_field(self, mod, bad):
        with pytest.raises(ValueError, match="tp_rr"):
            mod._v2config(SYMBOL, _geom(tp_rr=bad))
        with pytest.raises(ValueError, match="tp1_rr"):
            mod._v2config(SYMBOL, _geom(tp1_rr=bad))

    def test_direct_helper_agrees(self, mod):
        assert resolve_tp_rr(_geom(tp_rr=2.0, tp1_rr=1.5)) == 2.0
        assert resolve_tp_rr(_geom(tp1_rr=1.5)) == 1.5
        assert resolve_tp_rr(_geom()) == 1.0
        assert math.isfinite(resolve_tp_rr(_geom()))


# ---------------------------------------------------------------------------
# AC4 — Scope-3 records carry the active tp_rr
# ---------------------------------------------------------------------------


def _artifact(tp_rr):
    return {
        "schema": "fanout_candidate_v1",
        "sprint": "s",
        "candidate_id": "c-tp",
        "family": "f",
        "timeframe": "M15",
        "params": {},
        "tp_rr": tp_rr,
        "status": "completed",
        "git_tip": "tip",
        "run_config_md5": "md5",
        "walk_forward": {"go_nogo": True, "aggregated": {}, "windows": []},
        "confidence_scores": {},
    }


def test_ac4_trial_row_carries_tp_rr():
    row = run_fanout._trial_row_from_artifact(_artifact(1.5))
    assert row["tp_rr"] == 1.5


def test_ac4_summary_row_carries_tp_rr():
    row = run_fanout._row_from_artifact(_artifact(1.5))
    assert row["tp_rr"] == 1.5


def test_ac4_default_rows_gain_key_too():
    row = run_fanout._row_from_artifact(_artifact(1.0))
    assert row["tp_rr"] == 1.0
    legacy = _artifact(1.0)
    legacy.pop("tp_rr")  # pre-card artifact shape
    assert run_fanout._trial_row_from_artifact(legacy)["tp_rr"] is None


def test_ac4_run_candidate_resolves_from_geometry():
    # run_candidate resolves the active tp_rr from the candidate geometry
    # (cand geometry first, template geometry fallback) — verify the same
    # resolution inputs without running the walk-forward engine.
    family = next(
        name for name, grid in run_fanout.FAMILY_GRIDS_ALL.items()
        if getattr(grid.template_factory(), "geometry", {}).get("tp1_rr") is not None
    )
    template = run_fanout.FAMILY_GRIDS_ALL[family].template_factory()
    geom = dict(template.geometry)
    geom["tp_rr"] = 1.5
    cand = {"candidate_id": "x", "family": family, "timeframe": "H1",
            "params": {}, "geometry": geom}
    assert resolve_tp_rr(cand.get("geometry")
                         or getattr(template, "geometry", {})) == 1.5


# ---------------------------------------------------------------------------
# AC5 — guard matrix for the 1x-dist defect
# ---------------------------------------------------------------------------


def _defective_signal(cfg, direction, atr, entry=2700.0):
    """Replica of the defective build: target always from 1x dist."""
    pip = pip_size(cfg.symbol)
    sl_pips = min(max(atr * cfg.sl_atr_multiplier / pip, cfg.min_sl_pips),
                  cfg.hard_cap_sl_pips)
    dist = sl_pips * pip
    sign = 1.0 if direction == "long" else -1.0
    return {
        "entry": entry,
        "stop": entry - sign * dist,
        "tp1": entry + sign * dist,        # DEFECT: ignores cfg.tp_rr
    }


def test_ac5_guard_catches_defect_red():
    """The AC2 equality assertion FAILS against the defective build."""
    cfg = V2Config(symbol=SYMBOL, tp_rr=1.5)
    sig = _defective_signal(cfg, "long", 12.0)
    with pytest.raises(AssertionError):
        assert abs(sig["tp1"] - sig["entry"]) == pytest.approx(
            1.5 * abs(sig["entry"] - sig["stop"]), abs=1e-9)


def test_ac5_guards_removed_defect_stands_green():
    """With the guard (assertion) removed, the defect runs clean: the
    defective target equals the 1x-distance default and nothing raises."""
    cfg = V2Config(symbol=SYMBOL, tp_rr=1.5)
    for direction in ("long", "short"):
        sig = _defective_signal(cfg, direction, 12.0)
        dist = _expected_dist(cfg, 12.0)
        sign = 1.0 if direction == "long" else -1.0
        # The defect is indistinguishable from the default build here —
        # which is exactly why the guard (AC2 assertion) is required.
        assert sig["tp1"] == sig["entry"] + sign * dist


# ---------------------------------------------------------------------------
# Rework r1 — single-holder design: recorded tp_rr equals what ran
# ---------------------------------------------------------------------------


def _v2_family_template() -> Any:
    """A real template instance whose built strategy exposes a V2Config."""
    for name, grid in run_fanout.FAMILY_GRIDS_ALL.items():
        template = grid.template_factory()
        if "tp1_rr" not in getattr(template, "geometry", {}):
            continue
        strategy = template.build_strategy(template.default_params(), SYMBOL)
        # Only templates that DERIVE the knob from their geometry qualify:
        # a patched geometry must be visible in the built V2Config.
        if (
            hasattr(strategy, "config")
            and hasattr(strategy.config, "tp_rr")
            and type(template).__module__.endswith(
                ("confluence_grids", "confluence_htf_grids"))
        ):
            return template
    raise AssertionError("no v2 family with a geometry-driven tp_rr found")


@pytest.mark.parametrize("geom_rr", [1.5, 1.0])
def test_r1_built_config_readback_matches_holder(geom_rr, monkeypatch):
    """Holder init comes from template geometry and is OVERWRITTEN by the
    built V2Config at construction time — recorded == what ran (HIGH)."""
    template = _v2_family_template()
    monkeypatch.setattr(type(template), "geometry",
                        dict(type(template).geometry, tp_rr=geom_rr))
    holder = run_fanout._init_tp_rr_holder(template)
    assert holder["tp_rr"] == geom_rr
    strategy = run_fanout._construct_strategy(
        template, template.default_params(), SYMBOL, holder)
    assert strategy.config.tp_rr == geom_rr
    assert holder["tp_rr"] == strategy.config.tp_rr


def test_r1_stale_cand_dict_never_wins(monkeypatch):
    """A stale ``cand`` geometry (1.5) must not be recorded when the built
    config ran at 1.0: the holder only ever reflects template geometry +
    the built config, never ``cand``."""
    template = _v2_family_template()
    monkeypatch.setattr(type(template), "geometry",
                        dict(type(template).geometry, tp_rr=1.0))
    holder = run_fanout._init_tp_rr_holder(template)
    strategy = run_fanout._construct_strategy(
        template, template.default_params(), SYMBOL, holder)
    stale_cand = {"geometry": {"tp_rr": 1.5}}
    # The design property: recorded value equals the built config, so the
    # stale dict value is invisible to every artifact writer.
    assert holder["tp_rr"] == strategy.config.tp_rr == 1.0
    assert resolve_tp_rr(stale_cand["geometry"]) == 1.5  # dict is stale, not the holder


def test_r1_guard_catches_cand_dict_recording_red(monkeypatch):
    """Guard-matrix red run: a recorder that resolves from the ``cand``
    dict instead of the built config FAILS the HIGH equality guard."""
    template = _v2_family_template()
    monkeypatch.setattr(type(template), "geometry",
                        dict(type(template).geometry, tp_rr=1.0))
    holder = run_fanout._init_tp_rr_holder(template)
    strategy = run_fanout._construct_strategy(
        template, template.default_params(), SYMBOL, holder)
    cand = {"geometry": {"tp_rr": 1.5}}
    recorded: float = resolve_tp_rr(cand["geometry"])  # DEFECT: cand-dict recording
    with pytest.raises(AssertionError):
        assert recorded == strategy.config.tp_rr


def test_r1_tier0_holder_init_from_template_geometry(monkeypatch):
    """run_tier0_screen threads the caller's holder; with no window it
    stays at the template-geometry init value (nothing ran)."""
    template = _v2_family_template()
    monkeypatch.setattr(type(template), "geometry",
                        dict(type(template).geometry, tp_rr=1.5))
    family = next(
        name for name, grid in run_fanout.FAMILY_GRIDS_ALL.items()
        if grid.template_factory() is not None
    )
    holder = run_fanout._init_tp_rr_holder(template)
    verdict = run_fanout.run_tier0_screen(
        {"family": family, "params": {}, "candidate_id": "r1-t0"},
        [], {"effective_pips": 0.1}, SlippageConfig(), SYMBOL,
        holder=holder)
    assert holder["tp_rr"] == 1.5
    assert verdict["passed"] is False  # empty window -> low_trades kill
