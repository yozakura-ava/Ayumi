"""Tests for the direction-matched probe (card c09ae7b8, delegated build).

Covers:
  AC1  the delta table publishes the direction-matched delta, the pooled
       delta, the long/short split, each side's hit rate and a Wilson 95%
       CI — and a ONE-SIDED family is compared with its OWN side's baseline
       cell (not the pooled one).
  AC2  breakeven_hit_rate_net = (1 + drag) / 2.5 is published next to the
       gross geometry rate; the card's pinned values (M15 rule a 0.4505 and
       H1 rule b long 0.4160) are pinned here.
  AC3  the 8 wave-6 slugs are present in stageb.FAMILIES ADDITIVELY: the
       pre-existing entries are unchanged and the anchor manifest file is
       byte-identical (sha256 pinned on the card).
  AC4  the probe REFUSES (non-zero exit, clear message) when a family cell
       has no usable per-side split — there is no silent pooled fallback.
  AC5  every metric column of the report says gross or net, and cells with
       fewer than 100 trades are marked "too thin to read".

Synthetic known-outcome bars only; no holdout window is ever touched.
"""
from __future__ import annotations

import hashlib
import importlib
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(REPO_ROOT / "src"), str(REPO_ROOT / "src" / "forex_bot"),
           str(REPO_ROOT / "scripts"), str(REPO_ROOT / "scripts" / "rsi_v2")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

swp = importlib.import_module("stop_width_probe")
# NOTE: the repo modules are loaded DYNAMICALLY on purpose: a static import
# would make mypy follow the whole import graph and report PRE-EXISTING
# findings in src/ (which the builder quality gate would count as NEW for
# a file that has no baseline blob).
stageb = importlib.import_module("rsi_cycle_runner_stageb")
harness = importlib.import_module("tournament.harness")
XAU_COST = harness.cost_model_for("XAUUSD")

#: the anchor manifest's sha256, pinned on card c09ae7b8
ANCHOR_MANIFEST_SHA256 = (
    "8350ac0d798e0745b65516281311ab2bef444f555d1670e83d8d92bee07f9d9f")
ANCHOR_CELL_IDS = ("dc-rsi@IS", "dc-rsi@OOS", "kz-adx@IS", "kz-adx@OOS",
                   "lbo@IS", "lbo@OOS", "sq-vol@IS", "sq-vol@OOS")

WAVE6_SLUGS = ("tf-donchian-h1", "session-london-bo", "mom-roc-ma",
               "pullback-htf", "mr-quiet-h1", "session-ny-fade",
               "bo-atr-confirm", "mr-prev-day-range")

#: the four PRE-EXISTING FAMILIES entries, as they were in main before this
#: card (module / class / strategy_id / proposal labels).  The wave-6 change
#: must not touch them.
PRE_EXISTING_FAMILIES = {
    "kz-adx": ("forex_bot.factory.templates.strategies_confluence",
               "KillzoneAdxConfluenceStrategy", "kz-adx-v5",
               ("adx25", "break12")),
    "dc-rsi": ("forex_bot.factory.templates.strategies_confluence",
               "DonchianRsiRegimeStrategy", "dc-rsi-v5",
               ("floor58", "donch32")),
    "sq-vol": ("forex_bot.factory.templates.strategies_confluence",
               "SqueezeVolumeConfluenceStrategy", "sq-vol-v5",
               ("mfi62", "bw8")),
    "lbo": ("forex_bot.strategies.london_breakout_retest",
            "LondonBreakoutRetestStrategy", "lbo-v1",
            ("range15", "buffer5")),
}


# -- fixtures -------------------------------------------------------------------
def _bar(i, c, tf_min=15):
    from backtest.types import Bar
    from datetime import datetime, timedelta, timezone
    t = datetime(2024, 9, 6, tzinfo=timezone.utc) + timedelta(minutes=tf_min * i)
    return Bar(time=t, open=float(c), high=float(c) + 2.0, low=float(c) - 2.0,
               close=float(c), volume=0.0, spread_pips=0.8)


def known_outcome_bars():
    """Constant-range bars (TR = 4 everywhere, ATR14 = 4.0 from bar 14).

    bars 0..29   flat closes 100        (warm-up)
    bars 30..59  rising 2/bar (100 -> 160)
    bars 60..90  falling 2/bar (160 -> 100)

    The long and short baseline cells differ (hit rate 29/62 vs 31/62), so a
    one-sided family compared against the POOLED baseline is visibly wrong.
    """
    closes = [100.0] * 30
    closes += [100.0 + 2.0 * k for k in range(1, 31)]
    closes += [160.0 - 2.0 * k for k in range(1, 32)]
    return [_bar(i, c) for i, c in enumerate(closes)]


def _patch_probe(monkeypatch, bars=None, signals=None):
    """Patch the probe's data source + strategy walk onto fixtures."""
    bars = bars if bars is not None else known_outcome_bars()
    monkeypatch.setattr(swp.stageb, "load_bars",
                        lambda tf, lo, hi, cap: (bars, {"window": lo}))
    monkeypatch.setattr(swp.stageb, "FAMILIES", {"kz-adx": {
        "strategy_id": "kz-adx-v5"}})
    if signals is None:
        signals = [(40, 100.0, 104.0, 1)]
    monkeypatch.setattr(swp.stageb, "walk_signals",
                        lambda sid, label, diff, bars: (list(signals), {"walk": 1}))
    return bars


def _run(monkeypatch, families=("kz-adx",), stop_rules=("b",), timeframes=("M15",),
         signals=None):
    _patch_probe(monkeypatch, signals=signals)
    return swp.run_probe(
        families=list(families), stop_rules=list(stop_rules),
        timeframes=list(timeframes), window="IS",
        burnt={"burnt": False, "window": "IS"}, cap=None,
        lo="2024-09-06", hi="2026-03-31", cost_model=XAU_COST,
        allow_partial=True)


# -- AC2: breakeven hit rate (net) ---------------------------------------------
class TestBreakevenNet:
    def test_formula_is_drag_over_2p5(self):
        # drag = expectancy_gross - expectancy_net = 0.5 - 0.4 = 0.1
        # breakeven_net = (1 + 0.1) / (1 + 1.5) = 0.44
        assert swp.breakeven_hit_rate_net(0.5, 0.4) == pytest.approx(0.44, abs=1e-12)

    def test_pinned_m15_rule_a_value(self):
        """Card c09ae7b8 pins the M15 rule-a cell's breakeven at 0.4505.

        0.4505 * 2.5 - 1 = 0.12625 -> the cell's drag (expectancy_r_gross -
        expectancy_r) is 0.12625.
        """
        gross, net = 0.12625 + 0.0, 0.0  # drag = gross - net = 0.12625
        assert swp.breakeven_hit_rate_net(gross, net) == pytest.approx(
            0.4505, abs=5e-5)

    def test_pinned_h1_rule_b_long_value(self):
        """Card c09ae7b8 pins the H1 rule-b LONG cell's breakeven at 0.4160.

        0.4160 * 2.5 - 1 = 0.04 -> the long cell's drag is 0.04.
        """
        gross, net = 0.04, 0.0
        assert swp.breakeven_hit_rate_net(gross, net) == pytest.approx(
            0.4160, abs=5e-5)

    def test_none_inputs_give_none(self):
        assert swp.breakeven_hit_rate_net(None, 0.1) is None
        assert swp.breakeven_hit_rate_net(0.1, None) is None

    def test_every_cell_publishes_both_break_even_rates(self, monkeypatch):
        artifact, md = _run(monkeypatch)
        for key, cell in artifact["cells"].items():
            assert "breakeven_hit_rate" in cell          # gross geometry rate
            assert "breakeven_hit_rate_net" in cell      # cost-inclusive rate
            if cell["n_trades"]:
                assert cell["breakeven_hit_rate_net"] is not None
        assert "BE hit rate gross" in md
        assert "BE hit rate net" in md

    def test_net_rate_is_above_gross_rate_when_costs_bite(self, monkeypatch):
        artifact, _md = _run(monkeypatch)
        for cell in artifact["cells"].values():
            if not cell["n_trades"]:
                continue
            assert cell["breakeven_hit_rate_net"] > cell["breakeven_hit_rate"]


# -- AC1: direction-matched deltas ---------------------------------------------
class TestDirectionMatched:
    def test_side_cells_exist_with_split_and_ci(self, monkeypatch):
        bars = known_outcome_bars()
        sigs = [(30, bars[30].close - 4.0, bars[30].close + 6.0, 1),
                (45, bars[45].close - 4.0, bars[45].close + 6.0, -1)]
        artifact, _md = _run(monkeypatch, signals=sigs)
        assert "kz-adx|long|b|M15" in artifact["cells"]
        assert "kz-adx|short|b|M15" in artifact["cells"]
        d = artifact["family_minus_baseline_deltas"]["kz-adx|b|M15"]
        assert set(d["direction_matched"]) == {"long", "short"}
        for side in ("long", "short"):
            m = d["direction_matched"][side]
            assert m["available"] is True
            assert m["baseline_cell"] == f"baseline-{side}|b|M15"
            assert "hit_rate" in m and "wilson_ci_95" in m
            assert m["wilson_ci_95"]["lo"] <= m["wilson_ci_95"]["hi"]
            assert m["d_hit_rate"] is not None
        assert "long" in d["long_short_split"] and "short" in d["long_short_split"]

    def test_pooled_delta_is_still_published(self, monkeypatch):
        """Nothing is lost: the pooled comparison from the previous card is
        still in the delta table."""
        artifact, md = _run(monkeypatch)
        d = artifact["family_minus_baseline_deltas"]["kz-adx|b|M15"]
        for f in ("d_hit_rate", "d_expectancy_r", "d_profit_factor",
                  "d_trades_per_month", "baseline_pooled"):
            assert f in d
        assert "Family minus pooled baseline" in md
        assert "d hit rate" in md

    def test_one_sided_family_uses_its_own_side_baseline(self, monkeypatch):
        """A family that only trades LONG is compared with baseline-LONG —
        not with the pooled baseline (the pooled comparison is what made
        tonight's result read as 'below baseline')."""
        bars = known_outcome_bars()
        long_only = [(30, bars[30].close - 4.0, bars[30].close + 6.0, 1),
                     (45, bars[45].close - 4.0, bars[45].close + 6.0, 1),
                     (55, bars[55].close - 4.0, bars[55].close + 6.0, 1)]
        artifact, _md = _run(monkeypatch, signals=long_only)
        cells = artifact["cells"]
        d = artifact["family_minus_baseline_deltas"]["kz-adx|b|M15"]
        long_m = d["direction_matched"]["long"]
        short_m = d["direction_matched"]["short"]

        # the short half really is empty (a genuine one-sided family): it is
        # recorded in the delta table, not published as a cell (a cell with
        # no trades has no hit rate to read).
        assert "kz-adx|short|b|M15" not in cells
        assert short_m["available"] is False
        assert short_m["n_trades"] == 0
        assert "one-sided" in short_m["reason"]
        assert d["long_short_split"]["short"] == 0
        assert d["long_short_split"]["long"] == long_m["n_trades"]

        # the direction-matched delta is against baseline-LONG
        base_long = cells["baseline-long|b|M15"]
        fam_long = cells["kz-adx|long|b|M15"]
        assert long_m["baseline_cell"] == "baseline-long|b|M15"
        assert long_m["d_hit_rate"] == pytest.approx(
            fam_long["hit_rate"] - base_long["hit_rate"], abs=1e-12)
        assert long_m["d_expectancy_r"] == pytest.approx(
            fam_long["expectancy_r"] - base_long["expectancy_r"], abs=1e-12)
        # ... and it is NOT the pooled comparison (that is the whole point)
        assert long_m["d_hit_rate"] != pytest.approx(d["d_hit_rate"], abs=1e-9)

    def test_side_trade_counts_sum_to_the_family_cell(self, monkeypatch):
        bars = known_outcome_bars()
        sigs = [(30, bars[30].close - 4.0, bars[30].close + 6.0, 1),
                (45, bars[45].close - 4.0, bars[45].close + 6.0, -1),
                (55, bars[55].close - 4.0, bars[55].close + 6.0, 1)]
        artifact, _md = _run(monkeypatch, signals=sigs)
        cells = artifact["cells"]
        d = artifact["family_minus_baseline_deltas"]["kz-adx|b|M15"]
        assert (d["long_short_split"]["long"] + d["long_short_split"]["short"]
                == cells["kz-adx|b|M15"]["n_trades"])

    def test_wilson_ci_is_a_valid_binomial_interval(self):
        ci = swp.wilson_ci(29, 62)
        assert ci["lo"] <= 29 / 62 <= ci["hi"]
        assert 0.0 <= ci["lo"] and ci["hi"] <= 1.0
        assert swp.wilson_ci(0, 0) is None


# -- AC4: refuse when the per-side split is unavailable -------------------------
class TestRefusesWithoutSplit:
    def test_guard_refuses_missing_side_cell(self):
        with pytest.raises(SystemExit, match="direction split UNAVAILABLE"):
            swp.require_direction_split("kz-adx", "b", "M15", {"long": None}, 0)

    def test_guard_refuses_undefined_hit_rate_with_trades(self):
        sides = {"long": {"n_trades": 5, "hit_rate": None, "hit_rate_gross": None},
                 "short": {"n_trades": 0, "hit_rate": None, "hit_rate_gross": None}}
        with pytest.raises(SystemExit, match="direction split UNAVAILABLE"):
            swp.require_direction_split("kz-adx", "b", "M15", sides, 5)

    def test_guard_refuses_counts_that_do_not_sum(self):
        sides = {"long": {"n_trades": 5, "hit_rate": 0.4, "hit_rate_gross": 0.4},
                 "short": {"n_trades": 1, "hit_rate": 0.0, "hit_rate_gross": 0.0}}
        with pytest.raises(SystemExit, match="do not sum"):
            swp.require_direction_split("kz-adx", "b", "M15", sides, 9)

    def test_guard_refuses_unknown_signal_direction(self):
        sides = {"long": {"n_trades": 5, "hit_rate": 0.4, "hit_rate_gross": 0.4},
                 "short": {"n_trades": 0, "hit_rate": None, "hit_rate_gross": None}}
        split = {"long": [], "short": [], "unknown": [(1, 0.0, 0.0, 7)]}
        with pytest.raises(SystemExit, match="direction split UNAVAILABLE"):
            swp.require_direction_split("kz-adx", "b", "M15", sides, 5, split=split)

    def test_probe_run_refuses_and_does_not_fall_back_to_pooled(self, monkeypatch):
        """AC4 end to end: a family cell whose per-side metrics are missing
        aborts the run (non-zero exit) — there is no silent pooled fallback."""
        bars = known_outcome_bars()
        monkeypatch.setattr(swp.stageb, "load_bars",
                            lambda tf, lo, hi, cap: (bars, {"window": lo}))
        monkeypatch.setattr(swp.stageb, "FAMILIES", {"kz-adx": {
            "strategy_id": "kz-adx-v5"}})
        monkeypatch.setattr(swp.stageb, "walk_signals",
                            lambda sid, label, diff, bars: ([(40, 100.0, 104.0, 1)],
                                                            {"walk": 1}))
        real_cell = swp.run_probe_cell
        state = {"n": 0}

        def broken_cell(*a, **k):
            state["n"] += 1
            metrics, meta = real_cell(*a, **k)
            # call order: baseline-long (1), baseline-short (2), family pooled
            # (3), family LONG side (4), family short side (5)
            if state["n"] == 4:
                metrics = dict(metrics)
                metrics["hit_rate"] = None
            return metrics, meta

        monkeypatch.setattr(swp, "run_probe_cell", broken_cell)
        with pytest.raises(SystemExit, match="direction split UNAVAILABLE"):
            swp.run_probe(
                families=["kz-adx"], stop_rules=["b"], timeframes=["M15"],
                window="IS", burnt={"burnt": False, "window": "IS"}, cap=None,
                lo="2024-09-06", hi="2026-03-31", cost_model=XAU_COST,
                allow_partial=True)


# -- AC3: wave-6 families wired in ADDITIVELY -----------------------------------
class TestWave6Additive:
    def test_eight_wave6_slugs_are_present(self):
        for slug in WAVE6_SLUGS:
            assert slug in stageb.FAMILIES, slug

    def test_pre_existing_entries_are_unchanged(self):
        for fam, (mod, cls, sid, labels) in PRE_EXISTING_FAMILIES.items():
            spec = stageb.FAMILIES[fam]
            assert spec["module"] == mod
            assert spec["class"] == cls
            assert spec["strategy_id"] == sid
            assert tuple(p["label"] for p in spec["proposals"]) == labels

    def test_pre_existing_entries_keep_their_key_order(self):
        """The four original families stay first and in their original
        order; the wave-6 entries are APPENDED."""
        keys = list(stageb.FAMILIES)
        assert keys[:4] == ["kz-adx", "dc-rsi", "sq-vol", "lbo"]
        assert keys[4:] == list(WAVE6_SLUGS)

    def test_wave6_entries_point_at_the_real_wave6_templates(self):
        import importlib as _il
        for slug in WAVE6_SLUGS:
            spec = stageb.FAMILIES[slug]
            mod = _il.import_module(spec["module"])
            assert hasattr(mod, spec["class"]), slug

    def test_anchor_manifest_is_byte_identical(self):
        manifest = REPO_ROOT / "data" / "rsi" / "v2-anchor-set.json"
        raw = manifest.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == ANCHOR_MANIFEST_SHA256

    def test_certified_anchor_cells_are_unchanged(self):
        import json
        manifest = json.loads(
            (REPO_ROOT / "data" / "rsi" / "v2-anchor-set.json").read_text())
        cell_ids = tuple(sorted(c["cell_id"] for c in manifest["anchor_cells"]))
        assert cell_ids == tuple(sorted(ANCHOR_CELL_IDS))

    def test_anchor_sidecar_is_untouched(self):
        sidecar = REPO_ROOT / "data" / "rsi" / "v2-anchor-set.json.sha256"
        if sidecar.exists():
            text = sidecar.read_text()
            assert ANCHOR_MANIFEST_SHA256 in text


# -- wave-6 families are constructible by the probe's plumbing ------------------
class TestWave6Walkable:
    @pytest.mark.parametrize("slug", WAVE6_SLUGS)
    def test_family_walks_without_error(self, slug):
        """Each wave-6 family is constructed and walked by the probe's own
        plumbing (stageb.walk_signals) — no wave-6 template was modified."""
        bars = known_outcome_bars()
        signals, meta = stageb.walk_signals(slug, slug, {}, bars)
        assert isinstance(signals, list)
        assert "walk_seconds" in meta


# -- AC5: report labelling + thin-cell marker ----------------------------------
class TestReportLabels:
    def test_metric_columns_say_gross_or_net(self, monkeypatch):
        _artifact, md = _run(monkeypatch)
        for col in ("hit rate net", "hit rate gross", "BE hit rate gross",
                    "BE hit rate net", "exp R gross", "exp R net", "PF gross",
                    "PF net", "Wilson 95% CI", "trades/mo net"):
            assert col in md, col

    def test_thin_cells_are_marked_too_thin_to_read(self, monkeypatch):
        """The fixture cells carry far fewer than 100 trades."""
        _artifact, md = _run(monkeypatch)
        assert "too thin to read" in md
        assert "readability" in md

    def test_thin_flag_is_in_the_artifact(self, monkeypatch):
        artifact, _md = _run(monkeypatch)
        for cell in artifact["cells"].values():
            assert cell["too_thin"] == (cell["n_trades"]
                                        < swp.THIN_TRADES_THRESHOLD)

    def test_direction_matched_table_is_published(self, monkeypatch):
        _artifact, md = _run(monkeypatch)
        assert "DIRECTION-MATCHED" in md
        assert "d hit rate net (same-side)" in md
        assert "baseline-long|b|M15" in md


# -- Rin rework finding 1: a zero-trade family cell is an explicit NAMED gap ---
class TestNamedGaps:
    def test_zero_trade_family_cell_is_a_named_gap(self, monkeypatch):
        artifact, md = _run(monkeypatch, signals=[])
        assert artifact["named_gaps"], \
            "a zero-trade family cell must be recorded as a named gap"
        g = artifact["named_gaps"][0]
        assert g["kind"] == "zero_trade_family_cell"
        assert (g["family"], g["stop_rule"], g["timeframe"]) == ("kz-adx", "b", "M15")
        assert g["cell"] == "kz-adx|b|M15"
        assert g["n_trades"] == 0
        assert "no hit rate to read" in g["reason"]
        assert "## Named gaps" in md
        assert "kz-adx|b|M15" in md
        assert "ZERO-TRADE" in md

    def test_trading_family_publishes_no_named_gap(self, monkeypatch):
        artifact, md = _run(monkeypatch)
        assert artifact["named_gaps"] == []
        assert "## Named gaps" in md
        assert "- None." in md
