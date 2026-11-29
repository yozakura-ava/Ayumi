#!/usr/bin/env python3
"""Emit the template-grid candidate artifact (phase-2 runner input).

Writes the deterministic catalog from
:func:`forex_bot.factory.templates.catalog.build_candidate_catalog` as
JSON.  Run from the repo root (or any cwd — the output path is resolved
against the argument, default ``data/factory/template_grid_v2.json``
relative to the repo root).

Grid-quality hardening (card 7be928ff):
  * the generation summary reports the distinct-config count (target:
    every emitted candidate unique — dedupe happens before emission);
  * ``--trials PATH`` runs the DEFINITION-TIME axis-effectiveness check
    (``forex_bot.factory.axis_effectiveness``) of the declared grid axes
    against per-trial evidence (raw ``trials.jsonl`` or hygiene
    ``per_trial_rows.json``).  Any axis that altered no metric vector in
    ANY of its cells is REJECTED: the emitter exits 2 and writes no
    grid.  Partial no-ops are reported as warnings.

Tier-0 screen declaration (card ffe877cb): the emitter reports the
Tier-0 cheap-prefilter contract the factory runner enforces downstream
(one IS window, >= 30 trades per spec 4.4, IS PF > 1.05).  This is a
MIRROR for visibility only — the catalog JSON is intentionally untouched
(the committed-manifest byte-identity contract, card 7be928ff AC4, pins
``build_candidate_catalog()`` output) and the authoritative thresholds
live in ``scripts/factory/run_fanout.py``; the contract test pins this
mirror to the runner constants.

Usage:
    PYTHONPATH=src python3 scripts/factory/emit_template_grid.py \
        [--out data/factory/template_grid_v2.json] \
        [--trials data/bqes2/<sprint>/trials.jsonl]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_REPO_ROOT / "src" / "forex_bot"), str(_REPO_ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from forex_bot.factory.axis_effectiveness import (  # noqa: E402
    axis_effectiveness_report,
    load_trials_rows,
)
from forex_bot.factory.templates.catalog import (  # noqa: E402
    CANDIDATE_COUNT_BAND,
    FAMILY_GRIDS,
    TRIAL_BUDGET_CEILING,
    WF_WINDOWS,
    build_candidate_catalog,
)

#: Tier-0 cheap prefilter declaration (card ffe877cb).  MIRROR ONLY — the
#: authoritative thresholds live in scripts/factory/run_fanout.py
#: (TIER0_MIN_TRADES / TIER0_MIN_PF / TIER0_WINDOW_SCHEME); the contract
#: test pins this mirror to the runner constants.
TIER0_DECL = {
    "scheme": "first_is_window",
    "min_trades": 30,
    "min_profit_factor": 1.05,
    "kill_status": "killed_tier0",
    "kill_reasons": ["low_trades", "pf_below_floor"],
    "window": "evaluation slice of the first canonical WF window over the "
              "IS region (frozen holdout excluded)",
    "spec": "spec 4.4 trades floor; card ffe877cb "
            "(sprint 2026-11-16-ayumi-primary-factory)",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        default=str(_REPO_ROOT / "data" / "factory" / "template_grid_v3.json"),
        help="Output JSON path (default: data/factory/template_grid_v3.json)",
    )
    parser.add_argument(
        "--trials",
        default="",
        help="Optional per-trial evidence (trials.jsonl or hygiene "
        "per_trial_rows.json) for the definition-time axis-effectiveness "
        "check",
    )
    args = parser.parse_args(argv)

    catalog = build_candidate_catalog()
    math = catalog["grid_math"]
    count = math["candidate_count"]
    lo, hi = CANDIDATE_COUNT_BAND
    trials = math["total_trials"]
    status = "OK" if lo <= count <= hi and trials <= TRIAL_BUDGET_CEILING else "OUT-OF-BOUNDS"

    # Rin round-1 F1 (card 7be928ff): the definition-time axis-effectiveness
    # gate runs BEFORE any file write — a rejected grid must never reach
    # disk (the default --out IS the canonical manifest path).
    trials_rows: list[dict] = []
    report = None
    if args.trials:
        trials_rows = load_trials_rows(Path(args.trials))
        report = axis_effectiveness_report(
            trials_rows,
            {fid: tuple(grid.axes) for fid, grid in FAMILY_GRIDS.items()},
            axis_aliases={
                fid: dict(zip(grid.axis_abbrevs, grid.axes, strict=True))
                for fid, grid in FAMILY_GRIDS.items()
            },
        )
        for finding in report["rejected"]:
            print(
                f"axis-effectiveness: REJECTED  {finding['family']}:{finding['axis']} — "
                f"{finding['detail']} (definition-time rejection, card 7be928ff)",
                flush=True,
            )
        if report["rejected"]:
            for finding in report["warnings"]:
                print(f"axis-effectiveness: WARNING   {finding['family']}:{finding['axis']} — {finding['detail']}")
            print(
                f"FATAL: {len(report['rejected'])} no-op axis(es) rejected at "
                "definition time — grid NOT written; fix or drop the axis(es) "
                "in FAMILY_GRIDS before emitting a grid",
                flush=True,
            )
            return 2

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(catalog, indent=2, sort_keys=False) + "\n")

    print(
        f"{catalog['version']}: {count} candidates "
        f"(band {lo}-{hi}), {trials} walk-forward trials "
        f"({WF_WINDOWS} windows, ceiling {TRIAL_BUDGET_CEILING}) -> {out_path} [{status}]"
    )
    print(
        f"distinct configs: {math['distinct_config_count']}/{count} "
        f"(duplicates dropped pre-emission: {math['duplicate_configs_dropped']}; "
        f"unique enforced: {math['unique_configs_enforced']})"
    )
    print(
        f"tier0 screen: scheme={TIER0_DECL['scheme']} "
        f"min_trades={TIER0_DECL['min_trades']} "
        f"min_pf={TIER0_DECL['min_profit_factor']} "
        f"kill_status={TIER0_DECL['kill_status']} "
        "(runner-enforced prefilter, card ffe877cb)"
    )

    if report is not None:
        for finding in report["effective"]:
            print(f"axis-effectiveness: EFFECTIVE  {finding['family']}:{finding['axis']} — {finding['detail']}")
        for finding in report["warnings"]:
            print(f"axis-effectiveness: WARNING   {finding['family']}:{finding['axis']} — {finding['detail']}")
        for finding in report["unevaluated"]:
            print(f"axis-effectiveness: UNEVALUATED {finding['family']}:{finding['axis']} — {finding['detail']}")
        print(f"axis-effectiveness: PASS ({len(report['effective'])} effective, "
              f"{len(report['warnings'])} partial-no-op warnings, "
              f"{len(report['unevaluated'])} unevaluated)")
    return 0 if status == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
