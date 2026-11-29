#!/usr/bin/env python3
"""Cycle 005 E4: spread-elasticity sweep for P-sq-vol/tp1r2.5 (card a488abcf).

Re-runs the cycle-004 best cell sq-vol/tp1r2.5 ({"tp1_r": 2.5}) in SANDBOX on
the IS window (2024-09-06..2026-03-31, cap 60000) at four spread multipliers
x0.5 / x1 / x2 / x3 applied to the Liora cost-model spread_pips, and reports
the PF/expectancy sensitivity curve plus the cost elasticity dPF/dSpread.

Constraints honoured (bind):
- SANDBOX/capped IS cell only — NO OOS window is touched (audit G1: OOS burnt,
  E1 permutation-null FAIL-TO-REJECT p=1; no knob-proposal cells on any OOS
  window; new holdout needs explicit Owner confirmation). The knob delta-PF
  reference (0.3158) is read from the RECORDED cycle-004 JSON, not re-run.
- Level (a) proposals-only: nothing here applies to live config; the spread
  multiplier exists ONLY inside this script's in-process CostModel copies.

The x1.0 cell doubles as a 0-tolerance identity check against the recorded
cycle-004 cell (data/rsi/cycle-004-review.json#cells["sq-vol/tp1r2.5@IS"]).

Output: data/rsi/verify-e4-spread-elasticity.json
(schema ayumi.rsi.verify-e4-spread-elasticity.v1).

Concurrency note (card a488abcf, 2026-11-13): this file was rebuilt by
tsubaki after an unattributed concurrent writer replaced an earlier version
of it with a variant that sweeps IS AND OOS; per the card's binding
constraint the sweep here is IS-only.
"""

import argparse
import dataclasses
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
CARD_ID = "a488abcf-c579-4615-b26f-ba4f975aa064"
TIMEFRAME = "M15"
WINDOW = "IS"
CAP = 60000
SID = "sq-vol/tp1r2.5"
DIFF = {"tp1_r": 2.5}
MULTS = [0.5, 1.0, 2.0, 3.0]
# Cycle-004 observed max knob delta-PF for sq-vol/tp1r2.5 (OOS delta vs
# cycle-003 baseline: 0.7594850948509485 - 0.443661971830986 = 0.3158).
KNOB_DPF_REFERENCE = 0.3158
KNOB_DPF_BASIS = (
    "cycle-004 sq-vol/tp1r2.5 OOS PF 0.7594850948509485 minus cycle-003 "
    "sq-vol baseline OOS PF 0.443661971830986 (= 0.3158); units: PF per "
    "tp1_r knob step, read from the RECORDED cycle-004 review JSON (the OOS "
    "cell itself is NOT re-run here). The FLAG comparator below applies it "
    "to the fitted dPF/dSpread slope (PF per pip) per the card's literal "
    "criterion; the per-multiplier-step deltas are also reported so a "
    "reviewer can judge the unit mismatch transparently."
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _linfit(xs: list[float], ys: list[float]) -> dict[str, Any]:
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs, ys))
    r2 = 1.0 - ss_res / ss_tot if ss_tot else 1.0
    return {"slope_pf_per_pip": slope, "intercept_pf": intercept, "r_squared": r2}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=str(REPO_ROOT / "data" / "rsi" / "verify-e4-spread-elasticity.json"))
    ap.add_argument("--cap", type=int, default=CAP)
    args = ap.parse_args()

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import rsi_cycle_runner_stageb as R  # noqa: E402
    import tournament.harness as H  # noqa: E402

    # tp1_r is a proposal-evaluator knob, NOT a strategy kwarg — strip it on
    # the signal-walk path exactly like the cycle-004 runner (c4) did.
    _orig_walk = R.walk_signals

    def _walk_no_tp1(strategy_id, label, diff, bars):
        clean = {k: v for k, v in (diff or {}).items() if k != "tp1_r"}
        return _orig_walk(strategy_id, label, clean, bars)

    R.walk_signals = _walk_no_tp1

    base_cm = H.cost_model_for(R.SYMBOL)
    base_spread = float(base_cm.spread_pips)
    _orig_cmf = H.cost_model_for

    cells: dict[str, Any] = {}
    pfs: list[float] = []
    exp_rs: list[float] = []
    spreads: list[float] = []
    for mult in MULTS:
        scaled = base_spread * mult

        def _cmf(symbol, _s=scaled):
            cm = _orig_cmf(symbol)
            return dataclasses.replace(cm, spread_pips=_s) if cm is not None else None

        H.cost_model_for = _cmf
        try:
            cell, _bars = R.run_cell(SID, f"spreadX{mult:g}", DIFF, TIMEFRAME, WINDOW, args.cap)
        finally:
            H.cost_model_for = _orig_cmf
        t = cell["trades"]
        cells[f"x{mult:g}"] = {
            "spread_multiplier": mult,
            "cost_model_spread_pips": scaled,
            "n_trades": t["count"],
            "profit_factor": t["profit_factor"],
            "expectancy_r": t["expectancy_r"],
            "win_rate": t["win_rate"],
        }
        pfs.append(t["profit_factor"])
        exp_rs.append(t["expectancy_r"])
        spreads.append(scaled)
        print(f"[e4] x{mult:g} spread={scaled:g}pips n={t['count']} "
              f"PF={t['profit_factor']} expR={t['expectancy_r']}", flush=True)

    fit = _linfit(spreads, pfs)
    fit_r = _linfit(spreads, exp_rs)
    step_deltas = [
        {"from_multiplier": MULTS[i], "to_multiplier": MULTS[i + 1],
         "d_pips": spreads[i + 1] - spreads[i],
         "d_pf": pfs[i + 1] - pfs[i], "d_expectancy_r": exp_rs[i + 1] - exp_rs[i]}
        for i in range(len(MULTS) - 1)
    ]
    max_step_dpf = max(abs(d["d_pf"]) for d in step_deltas)

    # Identity check: x1.0 must reproduce the recorded cycle-004 cell exactly.
    recorded = json.load(open(REPO_ROOT / "data" / "rsi" / "cycle-004-review.json", encoding="utf-8"))
    rec = recorded["cells"][f"{SID}@{WINDOW}"]["trades"]
    identity = {
        "recorded_source": "data/rsi/cycle-004-review.json#cells[sq-vol/tp1r2.5@IS]",
        "recorded_pf": rec["profit_factor"],
        "recorded_expectancy_r": rec["expectancy_r"],
        "recorded_n_trades": rec["count"],
        "rerun_pf": cells["x1"]["profit_factor"],
        "rerun_expectancy_r": cells["x1"]["expectancy_r"],
        "rerun_n_trades": cells["x1"]["n_trades"],
        "pf_exact": rec["profit_factor"] == cells["x1"]["profit_factor"],
        "expectancy_exact": rec["expectancy_r"] == cells["x1"]["expectancy_r"],
        "count_exact": rec["count"] == cells["x1"]["n_trades"],
    }
    identity["all_exact"] = all(
        identity[k] for k in ("pf_exact", "expectancy_exact", "count_exact"))

    flag = abs(fit["slope_pf_per_pip"]) > KNOB_DPF_REFERENCE

    report = {
        "schema": "ayumi.rsi.verify-e4-spread-elasticity.v1",
        "card": CARD_ID,
        "experiment": "E4 spread-elasticity sweep",
        "cycle_under_test": "rsi-stage-b-cycle-004",
        "cell_under_test": {"strategy_id": SID, "diff": DIFF, "timeframe": TIMEFRAME,
                            "window": WINDOW, "bar_cap": args.cap,
                            "symbol": R.SYMBOL},
        "sandbox_constraints": {
            "windows_touched": [WINDOW],
            "oos_touched": False,
            "reason": "audit G1: OOS burnt (E1 permutation-null FAIL-TO-REJECT p=1); "
                      "no knob-proposal cells on any OOS window without explicit Owner confirmation",
            "autonomy_level": "a) proposals-only — nothing applies to live config; "
                              "spread multipliers exist only in in-process CostModel copies",
        },
        "baseline_spread_pips": base_spread,
        "baseline_spread_source": "tournament.harness cost_model_for(XAUUSD) (Liora table)",
        "cells": cells,
        "sensitivity": {
            "profit_factor_by_multiplier": {f"x{m:g}": p for m, p in zip(MULTS, pfs)},
            "expectancy_r_by_multiplier": {f"x{m:g}": e for m, e in zip(MULTS, exp_rs)},
            "adjacent_step_deltas": step_deltas,
            "max_abs_step_delta_pf": max_step_dpf,
        },
        "elasticity": {
            "fit": "ordinary least squares PF ~ spread_pips over the 4 sweep points",
            "d_pf_d_spread": fit,
            "d_expectancy_r_d_spread": fit_r,
            "knob_dpf_reference": KNOB_DPF_REFERENCE,
            "knob_dpf_basis": KNOB_DPF_BASIS,
        },
        "identity_check_vs_recorded_cycle004": identity,
        "flag": {
            "criterion": "|dPF/dSpread| > 0.3158 (cycle-004 max knob delta-PF for sq-vol/tp1r2.5)",
            "slope_pf_per_pip": fit["slope_pf_per_pip"],
            "flagged": flag,
            "note": "units differ (PF/pip vs PF/knob-step); per-multiplier-step deltas "
                    "are reported above for like-for-like reading",
        },
        "generated_at": _now(),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
        fh.write("\n")
    print(f"[e4] wrote {out} flagged={flag} identity_exact={identity['all_exact']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
