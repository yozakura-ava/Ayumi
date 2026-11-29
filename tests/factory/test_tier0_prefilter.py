"""Tier-0 cheap prefilter contract tests (card ffe877cb).

Pins the factory fanout Tier-0 screen (sprint 2026-11-16-ayumi-primary-factory):
  * deterministic verdict (same cell twice = same verdict);
  * kill-reason vocabulary is exactly ``low_trades | pf_below_floor``;
  * the screen window resolves to the declared IS slice and NEVER the
    OOS/holdout region (forced-path: holdout mutation cannot change the
    verdict);
  * ``--no-tier0`` is a true bypass (no screen call, no tier0 fields,
    golden pre-Tier-0 artifact key set);
  * a screen crash on the default ON path records + continues
    (poison-cell pin — rin r1 F-1);
  * Tier-0 overhead on a killed cell < 20% of the prior full-WF cell cost
    (measured on the same bars);
  * emitter mirror declaration agrees with the runner constants.
"""

from __future__ import annotations

import json
import math
import sys

import pytest  # noqa: E402 — per-test timeout marker below
from datetime import datetime, timedelta
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "factory"
sys.path.insert(0, str(SCRIPTS))

import run_fanout  # noqa: E402
from quant.walk_forward import WalkForwardValidator  # noqa: E402

CAND = {
    "candidate_id": "donchian-bo-h1-dc20-adx20",
    "family": "donchian_breakout_grid_v1",
    "family_slug": "donchian-bo",
    "timeframe": "H1",
    "params": {"donchian_period": 20, "adx_threshold": 20.0},
}
SPREAD_INFO = {"effective_pips": 3.0}
MINIMAL_RUN_CFG = {
    "fill_model": {"semantics": "replace"},
    "git": {"tip": "test-tip"},
    "_md5": "test-md5",
}


def _bars(n: int, tf_minutes: int = 15, base: float = 2600.0,
          amp: float = 0.03, start: datetime | None = None) -> list:
    """Deterministic OHLC bar series (no RNG): tiny oscillation around base."""
    from backtest.engine import Bar

    t0 = start or datetime(2024, 1, 1)
    out: list = []
    prev_close = base
    for i in range(n):
        close = base + amp * math.sin(i / 23.0)
        open_ = prev_close
        high = max(open_, close) + 0.02
        low = min(open_, close) - 0.02
        out.append(Bar(time=t0 + timedelta(minutes=tf_minutes * i),
                       open=open_, high=high, low=low, close=close, volume=1000.0))
        prev_close = close
    return out


def _screen(bars: list) -> dict:
    return run_fanout.run_tier0_screen(
        CAND, bars, SPREAD_INFO, run_fanout.SlippageConfig(), "XAUUSD")


def _strip_wall(verdict: dict) -> dict:
    return {k: v for k, v in verdict.items() if k != "wall_seconds"}


# ---------------------------------------------------------------------------
# Determinism (checklist: tier0_verdict_deterministic)
# ---------------------------------------------------------------------------


def test_tier0_verdict_deterministic():
    bars = _bars(12000)
    v1 = _screen(bars)
    v2 = _screen(bars)  # fresh engine + strategy build, identical inputs
    assert _strip_wall(v1) == _strip_wall(v2)
    assert isinstance(v1["wall_seconds"], float)
    assert v1["schema"] == "fanout_tier0_v1"
    assert v1["scheme"] == run_fanout.TIER0_WINDOW_SCHEME == "first_is_window"
    assert v1["region"] == "is_only"


# ---------------------------------------------------------------------------
# Kill-reason vocabulary (checklist: kill_reason_vocabulary_exact)
# ---------------------------------------------------------------------------


def test_kill_reason_vocabulary_exact():
    assert set(run_fanout.TIER0_KILL_REASONS) == {"low_trades", "pf_below_floor"}
    decide = run_fanout.tier0_decide
    # trades floor governs first — PF is irrelevant below the floor
    assert decide(0, 0.0) == (False, "low_trades")
    assert decide(29, 9.9) == (False, "low_trades")
    # at/above the floor, PF strictly greater than 1.05 required
    assert decide(30, 0.0) == (False, "pf_below_floor")
    assert decide(30, 1.05) == (False, "pf_below_floor")  # boundary: NOT > floor
    assert decide(31, 1.050001) == (True, None)
    assert decide(500, 99.0) == (True, None)
    # natural-engine kill on a flat (trade-starved) cell
    verdict = _screen(_bars(8000))
    assert verdict["passed"] is False
    assert verdict["reason"] == "low_trades"
    assert verdict["reason"] in run_fanout.TIER0_KILL_REASONS


# ---------------------------------------------------------------------------
# IS-only window resolution (checklist: tier0_window_is_is_only, forced path)
# ---------------------------------------------------------------------------


def test_tier0_window_is_is_only():
    n = 8000
    bars = _bars(n)
    holdout_bars = int(n * run_fanout.HOLDOUT_FRAC)
    bars_wf = bars[: n - holdout_bars]

    # resolved window == the canonical first WF window's evaluation (test)
    # slice, strictly inside the IS region
    validator = WalkForwardValidator(
        data=bars_wf, n_windows=run_fanout.WF_WINDOWS,
        train_ratio=run_fanout.TRAIN_RATIO, val_ratio=run_fanout.VAL_RATIO,
        overlap_ratio=run_fanout.OVERLAP_RATIO, embargo_bars=0)
    tr0, va0, te0 = next(iter(validator.split(bars_wf)))
    start = len(tr0) + len(va0)
    expected = bars_wf[start: start + len(te0)]
    resolved = run_fanout.tier0_window_bars(bars_wf)
    assert len(resolved) == len(expected)
    assert resolved[0] is expected[0]
    assert resolved[-1] is expected[-1]
    assert resolved[-1].time <= bars_wf[-1].time  # strictly inside the IS region

    # FORCED PATH: poison the holdout region (prices x1000) — the screen
    # verdict must be byte-identical, proving no holdout bar is ever read.
    poisoned = list(bars)
    for i in range(n - holdout_bars, n):
        b = bars[i]
        poisoned[i] = type(b)(time=b.time, open=b.open * 1000, high=b.high * 1000,
                              low=b.low * 1000, close=b.close * 1000,
                              volume=b.volume)
    v_clean = _screen(bars)
    v_poisoned = _screen(poisoned)
    assert _strip_wall(v_clean) == _strip_wall(v_poisoned)
    assert v_clean["window"]["last"] <= bars_wf[-1].time.isoformat()


# ---------------------------------------------------------------------------
# --no-tier0 true bypass (checklist: no_tier0_restores_prior_behavior)
# ---------------------------------------------------------------------------

GOLDEN_PRE_TIER0_KEYS = {
    "schema", "card", "sprint", "candidate_id", "family", "family_slug",
    "timeframe", "symbol", "params", "geometry", "anchor_strategy",
    "trades_per_year", "status", "engine_artifact", "data", "spread",
    "walk_forward", "confidence_scores", "confidence_features",
    "cost_model", "timing", "git_tip", "run_config_md5",
}


def _write_fixtures(tmp_path: Path,
                    candidates: list | None = None) -> tuple[Path, Path, Path, str]:
    cands = candidates if candidates is not None else [
        dict(CAND, geometry={}, anchor_strategy="")]
    grid = {
        "version": "tier0-test-grid",
        "symbol": "XAUUSD",
        "candidates": cands,
        "grid_math": {"candidate_count": len(cands)},
    }
    grid_path = tmp_path / "grid.json"
    grid_path.write_text(json.dumps(grid))

    data_dir = tmp_path / "bars"
    data_dir.mkdir()
    n = 8000  # H1 admission minimum
    t0 = datetime(2024, 1, 1)
    rows = []
    prev = 2600.0
    for i in range(n):
        close = 2600.0 + 0.03 * math.sin(i / 23.0)
        rows.append(f"{(t0 + timedelta(minutes=60 * i)):%Y-%m-%d %H:%M:%S},"
                    f"{prev:.2f},{max(prev, close) + 0.02:.2f},"
                    f"{min(prev, close) - 0.02:.2f},{close:.2f},1000")
        prev = close
    (data_dir / "XAUUSD_H1_full.csv").write_text(
        "Date,Open,High,Low,Close,Volume\n" + "\n".join(rows) + "\n")

    stats_path = tmp_path / "xauusd_spread_stats.json"
    stats_path.write_text(json.dumps(
        {"per_timeframe": {"H1": {"spread_pips": {"p90": 3.0}, "n": 100}}}))
    return grid_path, data_dir, stats_path, CAND["candidate_id"]


def _base_args(tmp_path: Path, grid_path: Path, data_dir: Path,
               stats_path: Path, out_dir: Path) -> list[str]:
    return [
        "--grid", str(grid_path), "--data-dir", str(data_dir),
        "--spread-stats", str(stats_path), "--out-dir", str(out_dir),
        "--only", CAND["candidate_id"],
    ]


def test_no_tier0_restores_prior_behavior(tmp_path, monkeypatch, capsys):
    # Four full fanout mains over 8000 H1 bars — needs the per-test timeout
    # raised above the repo-wide 30s pin in pytest.ini.
    grid_path, data_dir, stats_path, cid = _write_fixtures(tmp_path)
    # Synthetic-flat cells make every strategy.evaluate take the FULL
    # indicator path (cost grows with state size) — cap the scan for
    # speed; the bypass contract under test is scan-length independent.
    monkeypatch.setattr(run_fanout, "CONF_WINDOW_BARS", 150)

    # (a) flag defaults: --tier0 default ON, --no-tier0 flips it off (and
    #     run_fanout's parser is wired to the same dest/default)
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--tier0", dest="tier0", action="store_true", default=True)
    ap.add_argument("--no-tier0", dest="tier0", action="store_false")
    assert ap.parse_args([]).tier0 is True
    assert ap.parse_args(["--no-tier0"]).tier0 is False
    assert ap.parse_args(["--tier0"]).tier0 is True

    # (b) --no-tier0: screen must never run; artifact has NO tier0 fields
    #     and matches the golden pre-Tier-0 key set exactly
    def _boom(*a, **k):  # noqa: ANN002, ANN003
        raise AssertionError("run_tier0_screen must not run under --no-tier0")

    monkeypatch.setattr(run_fanout, "run_tier0_screen", _boom)
    out_a = tmp_path / "out_no_tier0"
    rc = run_fanout.main(_base_args(tmp_path, grid_path, data_dir, stats_path, out_a)
                         + ["--no-tier0"])
    assert rc == 0
    art_a = json.loads((out_a / f"{cid}.json").read_text())
    assert art_a["status"] == "completed"
    assert set(art_a.keys()) == GOLDEN_PRE_TIER0_KEYS
    assert "tier0_passed" not in art_a and "tier0" not in art_a
    monkeypatch.undo()

    # (c) default ON: crafted kill verdict -> killed artifact, NO walk_forward
    kill_verdict = {
        "schema": "fanout_tier0_v1", "passed": False, "reason": "low_trades",
        "scheme": "first_is_window", "region": "is_only",
        "window": {"n_bars": 192, "first": "2024-01-01T00:00:00",
                   "last": "2024-01-09T00:00:00"},
        "n_trades": 3, "profit_factor": 0.0,
        "thresholds": {"min_trades": 30, "min_profit_factor": 1.05},
        "wall_seconds": 0.001,
    }
    monkeypatch.setattr(run_fanout, "run_tier0_screen", lambda *a, **k: dict(kill_verdict))
    out_b = tmp_path / "out_kill"
    rc = run_fanout.main(_base_args(tmp_path, grid_path, data_dir, stats_path, out_b))
    assert rc == 0
    art_b = json.loads((out_b / f"{cid}.json").read_text())
    assert art_b["status"] == run_fanout.TIER0_KILL_STATUS == "killed_tier0"
    assert art_b["tier0_passed"] is False
    assert art_b["tier0_reason"] == "low_trades"
    assert art_b["tier0"] == kill_verdict
    assert "walk_forward" not in art_b  # killed cells never earn the full WF
    assert art_b["schema"] == "fanout_candidate_v1"
    # the killed cell is terminal on resume: a second main against the SAME
    # out_dir hits the skip list (SKIP line; artifact byte-identical)
    rc = run_fanout.main(_base_args(tmp_path, grid_path, data_dir, stats_path, out_b))
    assert rc == 0
    assert f"{cid} SKIP (resume: {run_fanout.TIER0_KILL_STATUS})" in capsys.readouterr().out
    assert json.loads((out_b / f"{cid}.json").read_text()) == art_b
    monkeypatch.undo()

    # (d) default ON: crafted survivor verdict -> full WF ran + flag beside
    #     the existing fields, reason None
    survivor_verdict = dict(kill_verdict, passed=True, reason=None,
                            n_trades=42, profit_factor=1.31)
    monkeypatch.setattr(run_fanout, "run_tier0_screen", lambda *a, **k: dict(survivor_verdict))
    out_c = tmp_path / "out_survivor"
    rc = run_fanout.main(_base_args(tmp_path, grid_path, data_dir, stats_path, out_c))
    assert rc == 0
    art_c = json.loads((out_c / f"{cid}.json").read_text())
    assert art_c["status"] == "completed"
    assert art_c["tier0_passed"] is True
    assert art_c["tier0_reason"] is None
    assert art_c["tier0"] == survivor_verdict
    assert art_c["walk_forward"]["n_windows"] == run_fanout.WF_WINDOWS
    # survivors differ from the golden set ONLY by the three tier0 fields
    assert set(art_c.keys()) - GOLDEN_PRE_TIER0_KEYS == {"tier0_passed", "tier0_reason", "tier0"}


test_no_tier0_restores_prior_behavior = pytest.mark.timeout(300)(
    test_no_tier0_restores_prior_behavior)


# ---------------------------------------------------------------------------
# Poison-cell resilience on the default ON path (rin r1 F-1 regression pin)
# ---------------------------------------------------------------------------


def test_poison_cell_screen_error_records_and_continues(tmp_path, monkeypatch, capsys):
    """rin r1 F-1 A/B, pinned: a cell that raises INSIDE run_tier0_screen
    must, on the default ON path, earn the standard error artifact + trials
    row + summary errors while the wave CONTINUES to the next cell — never
    the pre-fix behavior (bare KeyError traceback out of main, no artifact,
    no summary, resume jammed at the cell)."""
    grid_path, data_dir, stats_path, _ = _write_fixtures(
        tmp_path, candidates=[
            dict(CAND, candidate_id="poison-screen-h1", geometry={}, anchor_strategy=""),
            dict(CAND, candidate_id="healthy-after-poison-h1", geometry={}, anchor_strategy=""),
        ])
    # no --only: both grid cells must run (poison first, continuation second)
    args = ["--grid", str(grid_path), "--data-dir", str(data_dir),
            "--spread-stats", str(stats_path), "--out-dir", str(tmp_path / "out_poison")]
    monkeypatch.setattr(run_fanout, "CONF_WINDOW_BARS", 150)
    real_screen = run_fanout.run_tier0_screen

    def _poison_screen(cand, *a, **k):  # noqa: ANN002, ANN003
        if cand["candidate_id"] == "poison-screen-h1":
            raise KeyError("no_such_family_xyz")  # rin's live-proven poison shape
        return real_screen(cand, *a, **k)

    monkeypatch.setattr(run_fanout, "run_tier0_screen", _poison_screen)
    rc = run_fanout.main(args)
    # main RETURNED (a pre-fix abort raises straight out of run_tier0_screen)
    # and rc==1 because the poisoned cell earned exactly one summary error.
    assert rc == 1

    poison_art = json.loads((tmp_path / "out_poison" / "poison-screen-h1.json").read_text())
    assert poison_art["schema"] == "fanout_candidate_v1"
    assert poison_art["status"] == "error"
    assert poison_art["error"] == "KeyError: 'no_such_family_xyz'"

    # the wave continued: the NEXT cell ran the screen to its terminal
    # artifact (flat fixture -> natural low_trades kill), untouched by the
    # poison cell's crash
    healthy_art = json.loads(
        (tmp_path / "out_poison" / "healthy-after-poison-h1.json").read_text())
    assert healthy_art["status"] == run_fanout.TIER0_KILL_STATUS == "killed_tier0"
    assert healthy_art["tier0_reason"] == "low_trades"

    summary = json.loads((tmp_path / "run_summary.json").read_text())
    assert summary["funnel"]["artifacts_present"] == 2
    assert summary["funnel"]["killed_tier0"] == 1
    assert summary["funnel"]["errors"] == 1

    rows = [json.loads(line) for line in
            (tmp_path / "trials.jsonl").read_text().strip().splitlines()]
    assert [r["status"] for r in rows] == ["error", "killed_tier0"]
    assert "poison-screen-h1 ERROR: KeyError: 'no_such_family_xyz'" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Overhead budget on a killed cell (checklist: overhead_budget_killed_cell)
# ---------------------------------------------------------------------------


def test_overhead_budget_killed_cell(monkeypatch):
    # Same measurement shape as a real cell (tier0 window vs full WF +
    # confidence scan on the SAME bars), at test scale.  The synthetic-flat
    # confidence scan is quadratic in scan length, so the scan is capped;
    # capping SHRINKS the denominator, i.e. makes the <20% assertion
    # conservative (harder to pass), not easier.  Test-scale bound only:
    # no production-scale budget number is claimed or cited here — the
    # first real default-ON sweep records the live wall split for free
    # (kill lines print wall=; artifacts store both sides).
    monkeypatch.setattr(run_fanout, "CONF_WINDOW_BARS", 800)
    bars = _bars(20000)  # M15-class: holdout 4k, WF 16k, tier0 window test 480
    verdict = _screen(bars)
    assert verdict["passed"] is False  # killed cell (flat series: trade-starved)
    tier0_wall = verdict["wall_seconds"]

    art = run_fanout.run_candidate(
        dict(CAND), bars, SPREAD_INFO, run_fanout.SlippageConfig(),
        MINIMAL_RUN_CFG, 5000, "XAUUSD")
    full_wall = art["timing"]["wall_seconds"]

    ratio = tier0_wall / full_wall
    assert ratio < 0.20, (
        f"Tier-0 overhead {ratio:.1%} (tier0 {tier0_wall}s vs full cell "
        f"{full_wall}s) breaches the <20% killed-cell budget")


# ---------------------------------------------------------------------------
# Emitter mirror declaration agrees with runner constants
# ---------------------------------------------------------------------------


def test_emitter_tier0_declaration_matches_runner():
    import emit_template_grid  # noqa: PLC0415 — scripts-dir import

    decl = emit_template_grid.TIER0_DECL
    assert decl["scheme"] == run_fanout.TIER0_WINDOW_SCHEME
    assert decl["min_trades"] == run_fanout.TIER0_MIN_TRADES == 30  # spec 4.4
    assert decl["min_profit_factor"] == run_fanout.TIER0_MIN_PF == 1.05
    assert decl["kill_status"] == run_fanout.TIER0_KILL_STATUS
    assert decl["kill_reasons"] == list(run_fanout.TIER0_KILL_REASONS)
    assert "ffe877cb" in decl["spec"]
