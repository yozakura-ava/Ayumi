#!/usr/bin/env python3
"""E3 shim-neutrality control — card aa7f8630 (audit experiment E3, row 3).

Audit experiment: prove (or falsify) that the RSI runner's walk_signals shim
(scripts/rsi_cycle_runner_stageb.py) is BEHAVIOR-NEUTRAL for family baselines
vs the canonical harness signal-extraction path it mirrors.

PREMISE CHECK (recorded 2026-11-13): the card text said "the c3 runner path",
but scripts/rsi_cycle_runner_stageb_c3.py DOES NOT EXIST in the tree (only
stageb.py, _c4.py, _c5.py; `git log --all -- ..._c3.py` is empty). The
defensible comparator actually used here is:

  Path A (under test): scripts/rsi_cycle_runner_stageb.py -> walk_signals()
  Path B (comparator): src/tournament/harness.py ->
                       _extract_signals_from_strategy()

The shim exists to MIRROR the harness, so harness-vs-shim IS the neutrality
question.

Design (envelope-binding): ONE family baseline cell — dc-rsi (strategy_id
dc-rsi-v5), default geometry, diff={} — on 5,000 capped bars via the runner's
own load_bars (cap keeps the most recent bars). Both paths see the SAME bars;
the shape adaptation for path B is a pandas frame built from the loaded Bar
objects (columns open/high/low/close/time_utc/spread_pips) — bars themselves
are untouched. Zero tolerance (exact equality) on signal list, trade count and
expectancy_r. Level (a) only: nothing touches live config, engine, orders, DB.

Runs INSIDE the runner image ayumi-rsi-runner:rin-verify (host venv has no
pandas/duckdb; harness.py imports duckdb at module import time).

Usage (from repo root in container):
    python3 scripts/rsi_e3_shim_neutrality.py --out data/rsi/verify-e3-shim-neutrality.json
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import statistics
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT / "src"), str(REPO_ROOT / "src" / "forex_bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

SCHEMA = "ayumi-rsi-e3-shim-neutrality-v1"
CARD_ID = "aa7f8630-6b94-4f5c-9a84-a3d340256583"
STRATEGY_ID = "dc-rsi-v5"
BAR_CAP = 5000
WINDOW = "IS"
TIMEFRAME = "M15"
TOLERANCE = 0  # exact match required


def _load_runner():
    spec = importlib.util.spec_from_file_location(
        "rsi_cycle_runner_stageb", REPO_ROOT / "scripts" / "rsi_cycle_runner_stageb.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _fingerprint(signals, df, runner):
    """Trade metrics from a signal list, using the harness simulator + runner formulas."""
    from tournament.harness import _simulate_trades, cost_model_for

    trades = _simulate_trades(df, signals, cost_model=cost_model_for(runner.SYMBOL),
                              risk_per_trade=runner.RISK_PER_TRADE,
                              rr_target=runner.RR_FLOOR)
    outcomes_r = [t["pnl_fraction"] / runner.RISK_PER_TRADE for t in trades]
    wins = [r for r in outcomes_r if r > 0]
    losses = [r for r in outcomes_r if r <= 0]
    gross_profit = sum(wins)
    gross_loss = -sum(losses)
    return {
        "signal_count": len(signals),
        "n_trades": len(trades),
        "expectancy_r": statistics.mean(outcomes_r) if outcomes_r else None,
        "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else None,
        "bars_used": len(df),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/rsi/verify-e3-shim-neutrality.json")
    ap.add_argument("--git-sha", default=None,
                    help="commit sha the caller records (caller passes the actual HEAD); "
                         "falls back to a git probe only if omitted")
    args = ap.parse_args()

    import pandas as pd  # available only inside the runner image

    runner = _load_runner()

    bars, bmeta = runner.load_bars(TIMEFRAME, *runner.WINDOWS[WINDOW], BAR_CAP)
    print(f"[bars] {bmeta}")

    # --- Path A: the shim under test (walk_signals) -------------------------
    # NOTE: the runner's baseline convention passes the FAMILY id (family_of
    # splits on "/"); walk_signals resolves spec["strategy_id"] = dc-rsi-v5.
    sig_a, walk_meta = runner.walk_signals("dc-rsi", "e3-shim-neutrality", {}, bars)
    print(f"[pathA walk_signals] signals={len(sig_a)} meta={walk_meta}")

    # --- Path B: canonical harness extraction -------------------------------
    # SHAPE-ONLY adaptation: same Bar objects, re-expressed as a frame whose
    # columns are the exact per-bar values loaded above (open/high/low/close/
    # time/spread). Volume is 0.0 and spread 0.0 in the harness's own Bar
    # construction from frames, so those fields mirror harness semantics; the
    # OHLC + time series (which drive evaluate/_simulate_trades) are the SAME
    # bars path A walked.
    df = pd.DataFrame({
        "open": [b.open for b in bars],
        "high": [b.high for b in bars],
        "low": [b.low for b in bars],
        "close": [b.close for b in bars],
        "time_utc": [b.time for b in bars],
        "spread_pips": [float(b.spread_pips) for b in bars],
    })
    from tournament.harness import _extract_signals_from_strategy
    sig_b = _extract_signals_from_strategy(STRATEGY_ID, df)
    print(f"[pathB _extract_signals_from_strategy] signals={len(sig_b)}")

    # --- Compare at ZERO tolerance ------------------------------------------
    sig_lists_equal = sig_a == sig_b  # NOTE: int/float cross-type equality holds (1 == 1.0), so a 1 vs 1.0 signal encoding difference would NOT be caught here.
    fp_a = _fingerprint(sig_a, df, runner)
    fp_b = _fingerprint(sig_b, df, runner)
    deltas = {
        "d_signal_count": fp_a["signal_count"] - fp_b["signal_count"],
        "d_n_trades": fp_a["n_trades"] - fp_b["n_trades"],
        "d_expectancy_r": (fp_a["expectancy_r"] - fp_b["expectancy_r"])
                          if fp_a["expectancy_r"] is not None and fp_b["expectancy_r"] is not None
                          else None,
        "d_profit_factor": (fp_a["profit_factor"] - fp_b["profit_factor"])
                           if fp_a["profit_factor"] is not None and fp_b["profit_factor"] is not None
                           else None,
        "d_bars_used": fp_a["bars_used"] - fp_b["bars_used"],
    }
    # exact_match gate fails closed: any non-zero delta on n_trades,
    # expectancy_r, profit_factor or bars_used — or any signal-list mismatch —
    # fails the gate.
    exact_match = (deltas["d_n_trades"] == 0
                   and deltas["d_expectancy_r"] in (0, 0.0)
                   and deltas["d_profit_factor"] in (0, 0.0)
                   and deltas["d_bars_used"] == 0
                   and sig_lists_equal)
    verdict = ("PASS (scope: one family dc-rsi baseline, diff={}; neutrality "
               "NOT established for other families or knob/diff cells)"
               if exact_match else "FAIL")

    git_sha = None
    git_sha_unavailable_reason = None
    if args.git_sha:
        git_sha = args.git_sha
    else:
        try:
            import subprocess
            git_sha = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()
        except Exception as e:
            git_sha_unavailable_reason = f"git rev-parse HEAD failed: {e!r}"

    result = {
        "schema": SCHEMA,
        "card": CARD_ID,
        "premise_check": {
            "card_claimed_comparator": "scripts/rsi_cycle_runner_stageb_c3.py (c3 runner path)",
            "finding": ("scripts/rsi_cycle_runner_stageb_c3.py DOES NOT EXIST in the tree; "
                        "runner files present: rsi_cycle_runner_stageb.py, _c4.py, _c5.py; "
                        "'git log --oneline --all -- scripts/rsi_cycle_runner_stageb_c3.py' "
                        "returned empty. The comparator actually used is the canonical "
                        "harness path the shim mirrors (evidence below)."),
            "runner_files_present": ["scripts/rsi_cycle_runner_stageb.py",
                                     "scripts/rsi_cycle_runner_stageb_c4.py",
                                     "scripts/rsi_cycle_runner_stageb_c5.py"],
            "git_log_c3": "empty (no commits ever touched that path)",
        },
        "paths_compared": {
            "path_a_under_test": "scripts/rsi_cycle_runner_stageb.py:416 walk_signals()",
            "path_b_comparator": "src/tournament/harness.py:643 _extract_signals_from_strategy()",
        },
        "cell": {"family": "dc-rsi", "strategy_id": STRATEGY_ID, "diff": {},
                 "geometry": "default (TP1 = 1R, runner default)", "window": WINDOW,
                 "timeframe": TIMEFRAME, "bar_cap": BAR_CAP},
        "window": bmeta,
        "shape_adaptation": ("path B received a pandas DataFrame built column-wise from the "
                             "SAME Bar objects path A walked (open/high/low/close/time_utc/"
                             "spread_pips); bars themselves unaltered; no knob/diff applied"),
        "tolerance": TOLERANCE,
        "path_a": {**fp_a, "walk_meta": walk_meta,
                   "first_5_signals": [list(map(str, s)) for s in sig_a[:5]]},
        "path_b": {**fp_b, "first_5_signals": [list(map(str, s)) for s in sig_b[:5]]},
        "signal_lists_exactly_equal": sig_lists_equal,
        "deltas": deltas,
        "verdict": verdict,
        "command": ("docker run --rm -v <worktree>:/repo -w /repo "
                    "--entrypoint python3 ayumi-rsi-runner:rin-verify "
                    "scripts/rsi_e3_shim_neutrality.py --out data/rsi/verify-e3-shim-neutrality.json"),
        "git_sha": git_sha,
        "git_sha_unavailable_reason": git_sha_unavailable_reason,
        "scope": ("SINGLE CELL: dc-rsi baseline, diff={}, default geometry, IS window, "
                  "5000-bar cap. Shim neutrality is established ONLY for this family/"
                  "geometry/diff cell. Neutrality is NOT established for other families "
                  "(kz-adx, sq-vol, lbo, ...) which exercise different indicator paths, "
                  "and NOT for knob/diff cells. No extrapolation is licensed."),
        "not_verified": [
            "SINGLE CELL ONLY: shim neutrality is proven for the dc-rsi baseline cell "
            "(diff={}) and for NO other family/geometry/knob/diff cell",
            "neutrality NOT established for other families (kz-adx, sq-vol, lbo, ...) "
            "which exercise different indicator paths — no extrapolation licensed",
            "neutrality NOT established for knob/diff cells (diff={} only)",
            "proposal/knob cells NOT verified and NOT run (OOS window burnt; forbidden by card)",
            "OOS window NOT verified; IS window with 5000-bar cap only",
            "live engine / tournament / order path / config NOT exercised (level (a) evidence only)",
            "cost model exercised only via tournament.harness._simulate_trades inside this experiment",
        ],
    }

    out_path = REPO_ROOT / args.out
    out_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"[artifact] wrote {out_path}")
    print(f"[verdict] {verdict}")
    print(f"[pathA] {json.dumps(fp_a, sort_keys=True)}")
    print(f"[pathB] {json.dumps(fp_b, sort_keys=True)}")
    print(f"[deltas] {json.dumps(deltas, sort_keys=True)}")
    return 0 if exact_match else 1


if __name__ == "__main__":
    sys.exit(main())
