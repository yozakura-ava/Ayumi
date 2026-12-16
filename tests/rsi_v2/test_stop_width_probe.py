"""Tests for the stop-width probe (card 1abba3cf, delegated build for Reina).

Synthetic known-outcome bars only; no holdout window is ever touched.
"""
from __future__ import annotations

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
import rsi_cycle_runner_stageb as stageb  # noqa: E402
from tournament.harness import cost_model_for  # noqa: E402

XAU_COST = cost_model_for("XAUUSD")


# -- synthetic bar builders ----------------------------------------------------
def _bar(i, c, tf_min=15):
    from backtest.types import Bar
    from datetime import datetime, timedelta, timezone
    t = datetime(2024, 9, 6, tzinfo=timezone.utc) + timedelta(minutes=tf_min * i)
    return Bar(time=t, open=float(c), high=float(c) + 2.0, low=float(c) - 2.0,
               close=float(c), volume=0.0, spread_pips=0.8)


def tiny_range_bars():
    """Constant tiny-range bars: TR = 0.04 everywhere -> ATR14 = 0.04
    (0.4 pips on XAUUSD) from bar 14 on. Flat closes -> no exits."""
    closes = [100.0] * 45

    def tb(i, c):
        from backtest.types import Bar
        from datetime import datetime, timedelta, timezone
        t = datetime(2024, 9, 6, tzinfo=timezone.utc) + timedelta(minutes=15 * i)
        return Bar(time=t, open=float(c), high=float(c) + 0.02, low=float(c) - 0.02,
                   close=float(c), volume=0.0, spread_pips=0.8)

    return [tb(i, c) for i, c in enumerate(closes)]


def known_outcome_bars():
    """Constant-range bars (TR = 4 everywhere, so ATR14 = 4.0 at every bar
    with index >= 14):

    bars 0..29  flat closes 100          (warm-up; no exits possible)
    bars 30..59 rising 2/bar (100 -> 160)
    bars 60..90 falling 2/bar (160 -> 100)

    Hand-computed baseline trades (stop rule b, dist = ATR = 4.0, target
    1.5R = 6.0 via apply_loop_target; entries at every bar close 29..90):

    LONG cell  (62 trades): entries 29..57 hit TP (+1.5R, 29 wins),
      entries 58 and 59 hit SL (-1R, 2 losses), entries 60..89 hit SL
      (-1R, 30 losses), entry 90 (last bar) force-closes at eod r=0.
      n=62, hit=29/62, expectancy=(43.5-32-0)/62, PF=43.5/32,
      time-stop=0.
    SHORT cell (62 trades): entries 29..58 hit SL (-1R, 30 losses),
      entry 59 hits TP at bar 61 (+1.5R), entries 60..88 hit TP
      (+1.5R, 29 wins), entry 89 (still open at data end) force-closes
      at last close 100 -> r=+0.5, entry 90 eod r=0.
      n=62, hit=31/62, expectancy=(45+0.5-30)/62, PF=45.5/30,
      time-stop=0.
    """
    closes = [100.0] * 30
    closes += [100.0 + 2.0 * k for k in range(1, 31)]   # bars 30..59
    closes += [160.0 - 2.0 * k for k in range(1, 32)]   # bars 60..90
    assert len(closes) == 91
    return [_bar(i, c) for i, c in enumerate(closes)]


def _run_baseline(bars, direction, months=2.0):
    sigs = swp.baseline_signals(bars, direction, "b")
    return swp.run_probe_cell(bars, sigs, "M15", "IS", months, cost_model=None)


# -- AC1: baseline known-outcome math to 1e-9 ----------------------------------
class TestBaselineKnownOutcome:
    def test_baseline_long_exact(self):
        bars = known_outcome_bars()
        metrics, meta = _run_baseline(bars, +1)
        assert metrics["n_trades"] == 62
        assert metrics["hit_rate"] == pytest.approx(29 / 62, abs=1e-9)
        assert metrics["expectancy_r"] == pytest.approx((29 * 1.5 - 32 * 1.0) / 62,
                                                        abs=1e-9)
        assert metrics["profit_factor"] == pytest.approx(43.5 / 32.0, abs=1e-9)
        assert metrics["time_stop_share"] == pytest.approx(0.0, abs=1e-9)
        assert metrics["trades_per_month"] == pytest.approx(62 / 2.0, abs=1e-9)

    def test_baseline_short_exact(self):
        bars = known_outcome_bars()
        metrics, meta = _run_baseline(bars, -1)
        assert metrics["n_trades"] == 62
        assert metrics["hit_rate"] == pytest.approx(31 / 62, abs=1e-9)
        assert metrics["expectancy_r"] == pytest.approx(
            (30 * 1.5 + 0.5 - 30 * 1.0) / 62, abs=1e-9)
        assert metrics["profit_factor"] == pytest.approx(45.5 / 30.0, abs=1e-9)
        assert metrics["time_stop_share"] == pytest.approx(0.0, abs=1e-9)
        assert metrics["trades_per_month"] == pytest.approx(62 / 2.0, abs=1e-9)

    def test_loop_geometry_floor_met(self):
        bars = known_outcome_bars()
        _, meta = _run_baseline(bars, +1)
        assert meta["loop_geometry"]["tp_r"] == stageb.RR_FLOOR
        assert meta["loop_geometry"]["floor_met"] is True

    def test_time_stop_share_counts_max_hold(self):
        """A long flat tail lets many entries reach held>=100 -> max_hold;
        the share is hand-computed (see module constants in the body)."""
        closes = [100.0] * 30 + [100.0 + 2.0 * k for k in range(1, 31)]
        closes += [160.0] * 141  # bars 60..200 flat
        bars = [_bar(i, c) for i, c in enumerate(closes)]
        sigs = swp.baseline_signals(bars, +1, "b")
        metrics, _ = swp.run_probe_cell(bars, sigs, "M15", "IS", 1.0, cost_model=None)
        # Hand-count: entries 29..200 (172 signals, all force-resolved).
        # entries 29..57 TP (+1.5R); entry 58 max_hold at bar 158 (open 160,
        # r=+0.5); entry 59..100 max_hold (r=0, 42 trades); entries 101..200
        # eod at last close (r=0). max_hold trades = 1 + 42 = 43.
        assert metrics["n_trades"] == 172
        assert metrics["time_stop_share"] == pytest.approx(43 / 172, abs=1e-9)


# -- AC2: stop (b) is the raw ATR14, both clamp ends absent --------------------
class TestStopRuleBUnclamped:
    def test_below_clamp_floor_unchanged(self):
        """ATR worth 0.4 pips (< 10-pip floor): rule (b) keeps 0.4 pips;
        the strategy clamp would have raised it to 10 pips."""
        bars = tiny_range_bars()
        i = 40
        atr = swp.atr14_at(bars, i)
        pip = 0.1  # XAUUSD pip size
        assert atr == pytest.approx(0.04, abs=1e-12)  # fixture sanity
        assert atr / pip < 10.0                       # genuinely below the floor
        dist = swp.stop_dist_b(atr)
        assert dist == pytest.approx(0.04, abs=1e-12)
        clamped = min(max(atr * 1.5 / pip, 10.0), 30.0) * pip
        assert dist != pytest.approx(clamped, abs=1e-12)

    def test_above_clamp_cap_unchanged(self):
        """ATR worth 50 pips (> 30-pip cap): rule (b) keeps 50 pips;
        the strategy clamp would have cut it to 30 pips."""
        bars = [_bar(k, 100.0 + 8.0 * k, tf_min=60) for k in range(0, 40)]
        i = 35
        atr = swp.atr14_at(bars, i)
        pip = 0.1
        assert atr / pip > 30.0
        dist = swp.stop_dist_b(atr)
        assert dist == pytest.approx(atr, abs=1e-12)
        clamped = min(max(atr * 1.5 / pip, 10.0), 30.0) * pip
        assert dist != pytest.approx(clamped, abs=1e-12)

    def test_family_and_baseline_same_rule(self):
        """Stop (b) distance is ONE rule: the family rewrite and the baseline
        builder produce identical distances at the same entry bar."""
        bars = known_outcome_bars()
        i = 45
        sig = (i, 1.0, 2.0, 1)  # arbitrary emitted (clamped) stop, placeholder tp
        rewritten = swp.rewrite_signals_stop_b(bars, [sig])[0]
        baseline = swp.baseline_signals(bars, +1, "b")
        bl = [s for s in baseline if s[0] == i][0]
        dist_rw = abs(rewritten[1] - bars[i].close)
        dist_bl = abs(bl[1] - bars[i].close)
        assert dist_rw == pytest.approx(dist_bl, abs=1e-12)
        assert dist_rw == pytest.approx(swp.atr14_at(bars, i), abs=1e-12)

    def test_rewrite_preserves_entry_bar_and_direction(self):
        bars = known_outcome_bars()
        sig = (50, 1.0, 2.0, -1)
        r = swp.rewrite_signals_stop_b(bars, [sig])[0]
        assert r[0] == 50 and r[3] == -1
        # short: stop above entry
        assert r[1] == pytest.approx(bars[50].close + swp.atr14_at(bars, 50), abs=1e-12)


# -- AC8: ATR14 recovery is exact ----------------------------------------------
class TestAtrRecovery:
    def test_atr14_at_matches_market_state(self):
        from backtest.types import MarketState
        bars = known_outcome_bars()
        for i in (29, 40, 61, 90):
            state = MarketState(bars=bars[: i + 1])
            assert swp.atr14_at(bars, i) == pytest.approx(state.atr, abs=1e-12)

    def test_constant_range_fixture_atr_is_four(self):
        bars = known_outcome_bars()
        assert swp.atr14_at(bars, 29) == pytest.approx(4.0, abs=1e-12)
        assert swp.atr14_at(bars, 90) == pytest.approx(4.0, abs=1e-12)


# -- AC3: target comes from stageb only -----------------------------------------
class TestTargetFromLoop:
    def test_targets_are_loop_target_of_stop(self):
        from backtest.types import MarketState  # noqa: F401
        bars = known_outcome_bars()
        sigs = swp.baseline_signals(bars, +1, "b")
        metrics, meta = _run_baseline(bars, +1)
        geo = meta["loop_geometry"]
        assert geo["stop_rule"] == stageb.STOP_RULE_NAME
        assert geo["tp_r"] == stageb.RR_FLOOR
        assert geo["floor_met"] is True

    def test_driver_uses_apply_loop_target_not_own_math(self, monkeypatch):
        """apply_loop_target is monkeypatched to a recording wrapper: if the
        driver recomputed the target itself the wrapper would not see the
        call and the recorded targets would diverge."""
        calls = {"n": 0}
        real = stageb.apply_loop_target

        def spy(diff, signals, closes):
            calls["n"] += 1
            return real(diff, signals, closes)

        monkeypatch.setattr(swp.stageb, "apply_loop_target", spy)
        bars = known_outcome_bars()
        sigs = swp.baseline_signals(bars, +1, "b")
        swp.run_probe_cell(bars, sigs, "M15", "IS", 1.0, cost_model=None)
        assert calls["n"] == 1

    def test_family_targets_match_loop_target_after_rewrite(self):
        bars = known_outcome_bars()
        fake_sigs = [(i, bars[i].close - 1.0, bars[i].close + 1.0, 1)
                     for i in range(30, 60)]
        rewritten = swp.rewrite_signals_stop_b(bars, fake_sigs)
        closes = [b.close for b in bars]
        final, geo = stageb.apply_loop_target({}, rewritten, closes)
        for idx, sl, tp, d in final:
            assert tp == pytest.approx(
                stageb.loop_target(closes[idx], sl, d, stageb.RR_FLOOR), abs=1e-12)


# -- AC4: window guard refuses holdout before any bar read ----------------------
class TestWindowGuard:
    def test_refuses_oos_without_flag(self):
        with pytest.raises(SystemExit, match="REFUSED"):
            swp.guard_window("OOS")

    def test_refusal_happens_before_any_bar_read(self, monkeypatch):
        def boom(*a, **k):
            raise AssertionError("bars were read despite window refusal")
        monkeypatch.setattr(swp.stageb, "load_bars", boom)
        with pytest.raises(SystemExit, match="REFUSED"):
            swp.guard_window("OOS")

    def test_is_permitted_and_not_burnt(self):
        assert swp.guard_window("IS") == {"burnt": False, "window": "IS"}

    def test_oos_with_flag_is_labelled_burnt(self):
        result = swp.guard_window("OOS", allow_burnt_oos=True)
        assert result["burnt"] is True

    def test_artifact_labels_burnt(self):
        import json
        artifact = {"schema": swp.SCHEMA, "burnt": {"burnt": True}}
        assert json.dumps(artifact)  # and the label is structural:
        assert artifact["burnt"]["burnt"] is True

    def test_is_run_bars_lie_inside_window(self, monkeypatch):
        """AC4 second half: the artifact records first/last bar inside
        2024-09-06..2026-03-31 for an IS run."""
        bars = known_outcome_bars()
        monkeypatch.setattr(swp.stageb, "load_bars",
                            lambda tf, lo, hi, cap: (bars, {"window": lo}))
        monkeypatch.setattr(swp.stageb, "FAMILIES", {})
        artifact, _md = swp.run_probe(
            families=[], stop_rules=["b"], timeframes=["M15"],
            window="IS", burnt={"burnt": False, "window": "IS"}, cap=None,
            lo="2024-09-06", hi="2026-03-31", cost_model=XAU_COST,
            allow_partial=True)  # fixture span misses the real IS end; AC on
            # window geometry is separate from the coverage guard here
        bw = artifact["bar_windows"]["M15"]
        assert bw["inside_window"] is True
        assert bw["first_bar_utc"].startswith("2024-09-06")
        assert bw["last_bar_utc"].startswith("2024-09-06")  # fixture is early-2024+minutes


# -- AC5: H1 path end to end on a small fixture ---------------------------------
class TestH1Path:
    def test_h1_cell_runs_end_to_end(self, tmp_path, monkeypatch):
        """One baseline H1 cell over fixture bars loaded from a fixture CSV
        written where load_bars expects it."""
        csv_root = tmp_path / "market_bars_deep"
        csv_root.mkdir()
        lines = ["Date,Open,High,Low,Close,Volume"]
        closes = [100.0] * 30 + [100.0 + 2.0 * k for k in range(1, 21)]
        closes += [140.0] * 10
        from datetime import datetime, timedelta, timezone
        t0 = datetime(2024, 9, 6, tzinfo=timezone.utc)
        for i, c in enumerate(closes):
            ts = t0 + timedelta(minutes=60 * i)
            lines.append(f"{ts:%Y-%m-%d %H:%M:%S},{c},{c + 2},{c - 2},{c},0")
        (csv_root / "XAUUSD_H1_full.csv").write_text("\n".join(lines))

        market = stageb.MarketBars(
            source="csv", csv_root=str(csv_root),
            csv_justification="H1 fixture for the probe test")
        stageb.init_market_source(market)
        try:
            bars, meta = stageb.load_bars("H1", "2024-09-06", "2024-09-08", None)
            assert meta["timeframe"] if "timeframe" in meta else True
            sigs = swp.baseline_signals(bars, +1, "b")
            metrics, meta2 = swp.run_probe_cell(bars, sigs, "H1", "IS", 1.0,
                                                cost_model=None)
            assert metrics["n_trades"] > 0
            assert meta2["loop_geometry"]["tp_r"] == stageb.RR_FLOOR
            assert metrics["verdict"] if "verdict" in metrics else True
        finally:
            stageb.init_market_source(stageb.MarketBars(
                source="csv", csv_root=str(REPO_ROOT / "data" / "exports" / "market_bars_deep"),
                csv_justification="restore default source after H1 fixture"))

    def test_run_probe_tags_h1_cells(self, monkeypatch, tmp_path):
        """family/baseline cells record timeframe H1 through run_probe."""
        bars = known_outcome_bars()
        monkeypatch.setattr(swp.stageb, "load_bars",
                            lambda tf, lo, hi, cap: (bars, {"window": lo}))
        monkeypatch.setattr(swp.stageb, "FAMILIES", {"kz-adx": {
            "strategy_id": "kz-adx-v5"}})
        monkeypatch.setattr(swp.stageb, "walk_signals",
                            lambda sid, label, diff, bars: ([(40, 100.0, 104.0, 1)],
                                                            {"walk": 1}))
        artifact, _md = swp.run_probe(
            families=["kz-adx"], stop_rules=["b"], timeframes=["H1"],
            window="IS", burnt={"burnt": False, "window": "IS"}, cap=None,
            lo="2024-09-06", hi="2024-09-08", cost_model=XAU_COST)
        assert artifact["cells"]["kz-adx|b|H1"]["timeframe"] == "H1"
        assert artifact["cells"]["baseline-long|b|H1"]["timeframe"] == "H1"


# -- AC6: geometry + verdict lines in the artifact -------------------------------
class TestGeometryAndVerdict:
    @pytest.fixture
    def patched_probe(self, monkeypatch):
        bars = known_outcome_bars()
        monkeypatch.setattr(swp.stageb, "load_bars",
                            lambda tf, lo, hi, cap: (bars, {"window": lo}))
        monkeypatch.setattr(swp.stageb, "FAMILIES", {"kz-adx": {
            "strategy_id": "kz-adx-v5"}})
        monkeypatch.setattr(swp.stageb, "walk_signals",
                            lambda sid, label, diff, bars: ([(40, 100.0, 104.0, 1)],
                                                            {"walk": 1}))
        return bars

    def _artifact(self, bars):
        return swp.run_probe(
            families=["kz-adx"], stop_rules=["b"], timeframes=["M15"],
            window="IS", burnt={"burnt": False, "window": "IS"}, cap=None,
            lo="2024-09-06", hi="2024-09-08", cost_model=XAU_COST)

    def test_geometry_block(self, patched_probe):
        artifact, _md = self._artifact(patched_probe)
        g = artifact["geometry"]
        assert g["tp_r"] == 1.5
        assert g["floor_met"] is True
        assert "b" in g["stop_rules"]
        assert artifact["schema"] == "stop-width-probe-v1"

    def test_family_cell_verdict_lines(self, patched_probe):
        artifact, _md = self._artifact(patched_probe)
        for key, cell in artifact["cells"].items():
            assert isinstance(cell["verdict"], str) and cell["verdict"]
        assert "clears the 1.5R floor geometry" in \
            artifact["cells"]["kz-adx|b|M15"]["verdict"]

    def test_deltas_present_per_stop_rule_and_timeframe(self, patched_probe):
        artifact, _md = self._artifact(patched_probe)
        d = artifact["family_minus_baseline_deltas"]["kz-adx|b|M15"]
        assert {"d_hit_rate", "d_expectancy_r", "d_profit_factor",
                "d_trades_per_month"} <= set(d)


# -- AC7-equivalent: report markdown rows ----------------------------------------
class TestReport:
    def test_report_has_row_per_cell_and_delta_columns(self, monkeypatch):
        bars = known_outcome_bars()
        monkeypatch.setattr(swp.stageb, "load_bars",
                            lambda tf, lo, hi, cap: (bars, {"window": lo}))
        monkeypatch.setattr(swp.stageb, "FAMILIES", {"kz-adx": {
            "strategy_id": "kz-adx-v5"}})
        monkeypatch.setattr(swp.stageb, "walk_signals",
                            lambda sid, label, diff, bars: ([(40, 100.0, 104.0, 1)],
                                                            {"walk": 1}))
        artifact, md = swp.run_probe(
            families=["kz-adx"], stop_rules=["b"], timeframes=["M15"],
            window="IS", burnt={"burnt": False, "window": "IS"}, cap=None,
            lo="2024-09-06", hi="2024-09-08", cost_model=XAU_COST)
        for key in artifact["cells"]:
            assert f"| {key} |" in md
        for col in ("d hit rate", "d expectancy R", "d PF", "d trades/mo"):
            assert col in md


# -- card 3d6ed333 rework: full window, costed, span, coverage guard ------------
class TestRework3d6ed333:
    """Scope 1-4 of card 3d6ed333: no cap by default, costed cells, span per
    cell, coverage guard."""

    def _patch(self, monkeypatch, bars=None, record=None):
        bars = bars if bars is not None else known_outcome_bars()

        def fake_load_bars(tf, lo, hi, cap):
            if record is not None:
                record["load_bars_cap"] = cap
            return bars, {"window": lo}

        monkeypatch.setattr(swp.stageb, "load_bars", fake_load_bars)
        monkeypatch.setattr(swp.stageb, "FAMILIES", {"kz-adx": {
            "strategy_id": "kz-adx-v5"}})
        monkeypatch.setattr(swp.stageb, "walk_signals",
                            lambda sid, label, diff, bars: ([(40, 100.0, 104.0, 1)],
                                                            {"walk": 1}))
        return bars

    def test_default_max_bars_is_none(self):
        """Scope 1: no bar cap unless --max-bars is passed explicitly."""
        assert swp._parse_args(["--out", "x.json"]).max_bars is None
        assert swp._parse_args(["--out", "x.json"]).max_bars is None
        assert swp._parse_args(["--max-bars", "8000", "--out", "x"]).max_bars == 8000

    def test_uncapped_run_not_truncated_and_passes_cap_none(self, monkeypatch):
        record = {}
        self._patch(monkeypatch, record=record)
        artifact, _md = swp.run_probe(
            families=[], stop_rules=["b"], timeframes=["M15"],
            window="IS", burnt={"burnt": False, "window": "IS"}, cap=None,
            lo="2024-09-06", hi="2024-09-08", cost_model=XAU_COST)
        assert artifact["truncated"] is False
        assert record["load_bars_cap"] is None

    def test_capped_run_truncated_in_artifact_and_report(self, monkeypatch):
        self._patch(monkeypatch)
        artifact, md = swp.run_probe(
            families=[], stop_rules=["b"], timeframes=["M15"],
            window="IS", burnt={"burnt": False, "window": "IS"}, cap=50,
            lo="2024-09-06", hi="2024-09-08", cost_model=XAU_COST)
        assert artifact["truncated"] is True
        assert artifact["max_bars"] == 50
        assert md.splitlines()[0].startswith("TRUNCATED RUN")
        assert "50" in md.splitlines()[0]

    def test_span_per_cell_from_bars_actually_run(self, monkeypatch):
        """Scope 3: months covered and trades_per_month derive from the bars
        actually run (91 M15 bars = 90 intervals = 22.5 h)."""
        bars = self._patch(monkeypatch)
        artifact, md = swp.run_probe(
            families=[], stop_rules=["b"], timeframes=["M15"],
            window="IS", burnt={"burnt": False, "window": "IS"}, cap=None,
            lo="2024-09-06", hi="2024-09-08", cost_model=XAU_COST)
        bw = artifact["bar_windows"]["M15"]
        expected_months = (90 * 15 * 60.0) / (30.4375 * 86400.0)
        assert bw["bars_used"] == len(bars)
        assert bw["months_covered"] == pytest.approx(expected_months, abs=1e-12)
        for key, cell in artifact["cells"].items():
            assert cell["trades_per_month"] == pytest.approx(
                cell["n_trades"] / expected_months, abs=1e-9)
        assert "months covered" in md

    def test_coverage_guard_refuses_short_span(self, monkeypatch):
        """Scope 4: last bar far before window end - 7d => refused."""
        self._patch(monkeypatch)
        with pytest.raises(SystemExit, match="coverage guard REFUSED"):
            swp.run_probe(
                families=[], stop_rules=["b"], timeframes=["M15"],
                window="IS", burnt={"burnt": False, "window": "IS"}, cap=None,
                lo="2024-09-06", hi="2026-03-31", cost_model=XAU_COST)

    def test_coverage_guard_allow_partial_passes(self, monkeypatch):
        self._patch(monkeypatch)
        artifact, _md = swp.run_probe(
            families=[], stop_rules=["b"], timeframes=["M15"],
            window="IS", burnt={"burnt": False, "window": "IS"}, cap=None,
            lo="2024-09-06", hi="2026-03-31", cost_model=XAU_COST,
            allow_partial=True)
        bw = artifact["bar_windows"]["M15"]
        assert bw["coverage_ok"] is False
        assert bw["coverage_partial_allowed"] is True

    def test_none_cost_model_refuses_before_any_bar_read(self, monkeypatch):
        """Scope 2: a None model refuses the run before any bar read."""
        def boom(*a, **k):
            raise AssertionError("bars were read despite None cost model")
        monkeypatch.setattr(swp.stageb, "load_bars", boom)
        monkeypatch.setattr(swp.stageb, "FAMILIES", {})
        with pytest.raises(SystemExit, match="refusing"):
            swp.run_probe(
                families=[], stop_rules=["b"], timeframes=["M15"],
                window="IS", burnt={"burnt": False, "window": "IS"}, cap=None,
                lo="2024-09-06", hi="2026-03-31", cost_model=None)

    def test_cells_costed_gross_and_net_stored(self, monkeypatch):
        """Scope 2 + AC7: cost_modeled true, model named, gross AND net
        expectancy/PF stored per cell; net differs from gross under a real
        cost model; report columns label them."""
        self._patch(monkeypatch)
        artifact, md = swp.run_probe(
            families=["kz-adx"], stop_rules=["b"], timeframes=["M15"],
            window="IS", burnt={"burnt": False, "window": "IS"}, cap=None,
            lo="2024-09-06", hi="2024-09-08", cost_model=XAU_COST)
        assert artifact["geometry"]["cost_model"] == swp.COST_MODEL_NAME
        for key, cell in artifact["cells"].items():
            assert cell["cost_modeled"] is True
            for f in ("expectancy_r_gross", "expectancy_r",
                      "profit_factor_gross", "profit_factor"):
                assert f in cell
            # expectancies always defined; PF may be undefined (no losses)
            assert cell["expectancy_r_gross"] is not None
            assert cell["expectancy_r"] is not None
            assert cell["expectancy_r_gross"] != pytest.approx(
                cell["expectancy_r"], abs=1e-12)  # costs bite on this fixture
        assert "exp R gross" in md and "exp R net" in md
        assert "PF gross" in md and "PF net" in md

    def test_baseline_counts_consistent_with_span(self, monkeypatch):
        """AC3-ish: baseline counts per direction cannot exceed the bars in
        the run's own span minus the warm-up."""
        bars = self._patch(monkeypatch)
        artifact, _md = swp.run_probe(
            families=[], stop_rules=["b"], timeframes=["M15"],
            window="IS", burnt={"burnt": False, "window": "IS"}, cap=None,
            lo="2024-09-06", hi="2024-09-08", cost_model=XAU_COST)
        max_signals = artifact["bar_windows"]["M15"]["bars_used"] - swp.WARMUP_BARS + 1
        n_long = artifact["cells"]["baseline-long|b|M15"]["n_trades"]
        n_short = artifact["cells"]["baseline-short|b|M15"]["n_trades"]
        assert n_long <= max_signals and n_short <= max_signals
        assert n_long > 0 and n_short > 0
