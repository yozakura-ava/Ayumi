#!/usr/bin/env python3
"""Cycle 004: TP1-geometry (tp1_r) proposal sweep for Stage-B families.

Level (a) proposals only — nothing here applies to live config (Owner-owned
K7).  Reuses the cycle-003 runner verbatim: same run_cell(), same WINDOWS,
same cost model, same RR floor anchor (re-read from the governing spec, never
rotated).  Only knob swept: {"tp1_r": <float>} (post-signal-extraction TP1
rewrite; default geometry TP1 = 1R untouched).

Baselines are NOT re-run; cycle-003-review.json carries them and its numbers
are used verbatim for PF / expectancy deltas.

Usage:
    python3 scripts/rsi_cycle_runner_stageb_c4.py [--smoke] [--max-bars N]
Emits data/rsi/cycle-004-review.json (schema rsi_cycle_review_v2).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import rsi_cycle_runner_stageb as R  # noqa: E402

# Caller-side shim: walk_signals forwards the WHOLE diff to the strategy
# constructor, but tp1_r is a proposal-evaluator knob (post-signal-extraction
# TP1 rescale inside run_cell), not a strategy parameter.  Strip it on the
# signal-walk path only; run_cell still reads diff["tp1_r"] for the exit
# geometry.  The runner itself is unmodified.
_orig_walk_signals = R.walk_signals


def _walk_signals_no_tp1(strategy_id, label, diff, bars):
    clean = {k: v for k, v in (diff or {}).items() if k != "tp1_r"}
    return _orig_walk_signals(strategy_id, label, clean, bars)


R.walk_signals = _walk_signals_no_tp1

CYCLE_ID = "rsi-stage-b-cycle-004"
CARD = "39e2f8bc-714f-447d-8e92-0e2c6c445fa6"
BASELINE_REVIEW = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               os.pardir, "data", "rsi", "cycle-003-review.json")
OUT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        os.pardir, "data", "rsi", "cycle-004-review.json")

# tp1_r-only proposal cells.  Geometry grids per family; lbo gets the thin
# grid (1.5/2.0 only) per card scope.  NO other parameter diffs.
TP1_GRIDS: dict[str, list[float]] = {
    "kz-adx": [1.5, 2.0, 2.5],
    "dc-rsi": [1.5, 2.0, 2.5],
    "sq-vol": [1.5, 2.0, 2.5],
    "lbo":    [1.5, 2.0],
}
TIMEFRAME = "M15"
RR_FLOOR = R.RR_FLOOR


def _plan() -> list[tuple[str, str, dict]]:
    plans = []
    for fam, grid in TP1_GRIDS.items():
        for geom in grid:
            label = f"tp1r{geom:g}"
            plans.append((fam, label, {"tp1_r": geom}))
    return plans


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--max-bars", type=int, default=60000)
    ap.add_argument("--smoke", action="store_true")
    args = ap.parse_args()
    cap = 300 if args.smoke else args.max_bars

    baselines = json.load(open(BASELINE_REVIEW))
    bcells = baselines["cells"]

    floor_anchor = R._rr_floor_anchor()

    cells: dict[str, Any] = {}
    for fam, label, diff in _plan():
        sid = f"{fam}/{label}"
        for window in R.WINDOWS:
            key = f"{sid}@{window}"
            cell, _bars = R.run_cell(sid, label, diff, TIMEFRAME, window, cap)
            cells[key] = cell
            t = cell["trades"]
            print(f"[c4] {key}: n={t['count']} PF={t['profit_factor']} "
                  f"expR={t['expectancy_r']} "
                  f"capW={cell['capturable_reward']['mean_gross_win_r']}",
                  flush=True)

    # gate verdicts: capturable_reward_rr vs Owner-owned floor 1.5, plus
    # PF / expectancy deltas against the cycle-003 baselines (read verbatim).
    proposals = []
    n_pass = 0
    for fam, label, diff in _plan():
        pid = f"P-{fam}/{label}-{TIMEFRAME}"
        sid = f"{fam}/{label}"
        var_is = cells[f"{sid}@IS"]
        var_oos = cells[f"{sid}@OOS"]
        base_is = bcells[f"{fam}@IS"]
        base_oos = bcells[f"{fam}@OOS"]
        cap_r = var_is["capturable_reward"]["mean_gross_win_r"]
        cap_rr = round(cap_r, 4) if cap_r is not None else None
        floor_ok = cap_rr is not None and cap_rr >= RR_FLOOR
        d_pf = (var_oos["trades"]["profit_factor"] or 0) - (base_oos["trades"]["profit_factor"] or 0)
        d_exp = (var_oos["trades"]["expectancy_r"] or 0) - (base_oos["trades"]["expectancy_r"] or 0)
        verdict = "PASS" if floor_ok else "FAIL"
        reasons = []
        if cap_rr is None:
            reasons.append("R:R unavailable (no IS gross wins to measure capturable reward)")
        elif not floor_ok:
            reasons.append(f"capturable_reward_rr {cap_rr} < floor {RR_FLOOR}")
        if not floor_ok:
            n_pass += 0
        else:
            n_pass += 1
        proposals.append({
            "proposal_id": pid, "family": fam,
            "strategy_id": R.FAMILIES[fam]["strategy_id"],
            "timeframe": TIMEFRAME,
            "parameter_diff": diff,
            "hypothesis": (
                f"TP1 geometry widened from 1R to {diff['tp1_r']:g}R: the "
                "cycle-003 OOS expMFE p75 (~1.8-2.4R) shows the 1R exit "
                "leaves capturable headroom on the table."),
            "in_sample": {"window": R.WINDOWS["IS"], **var_is["bars"], **var_is["trades"],
                          "capturable_reward_rr": cap_rr},
            "out_of_sample": {"window": R.WINDOWS["OOS"], **var_oos["bars"], **var_oos["trades"]},
            "deltas_vs_cycle003_baseline": {
                "baseline_cycle_id": baselines["cycle_id"],
                "pf_delta_oos": round(d_pf, 4),
                "expectancy_r_delta_oos": round(d_exp, 4),
            },
            "gate": {
                "metric": "capturable_reward_rr", "floor": RR_FLOOR,
                "floor_version_hash": floor_anchor["version_hash"],
                "value": cap_rr, "verdict": verdict,
                "reasons": reasons,
            },
        })

    review = {
        "schema": "rsi_cycle_review_v2",
        "cycle_id": CYCLE_ID,
        "card": CARD,
        "stage": "B",
        "autonomy_level": "a) proposals-only (nothing applies to live config; Owner-owned K7)",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "symbol": R.SYMBOL,
        "timeframes": [TIMEFRAME],
        "bar_cap_per_cell": cap,
        "smoke": bool(args.smoke),
        "knob": "tp1_r (TP1 distance in R; post-signal-extraction rewrite; default 1R unchanged)",
        "rr_floor": floor_anchor,
        "baselines_source": {"cycle_id": baselines["cycle_id"],
                             "path": os.path.relpath(BASELINE_REVIEW)},
        "cells": cells,
        "proposals": proposals,
        "verdict": {
            "proposals_total": len(proposals),
            "proposals_pass_floor": n_pass,
            "gate": "capturable_reward_rr >= %.1f" % RR_FLOOR,
        },
        "cycle_findings": [
            "Cycle 004 is a tp1_r-only geometry sweep; no strategy-parameter "
            "diffs are touched.  Baselines are carried verbatim from "
            "cycle-003 (not re-run) so deltas are same-runner comparable.",
            "Level (a): proposals only.  Adoption of any geometry requires "
            "Owner's explicit floor/ruling action; this artifact proposes.",
        ],
    }

    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w") as fh:
        json.dump(review, fh, indent=1)
    print(f"[c4] wrote {OUT_PATH} ({len(cells)} cells, "
          f"{n_pass}/{len(proposals)} pass floor)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
