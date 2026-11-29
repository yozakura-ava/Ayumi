#!/usr/bin/env python3
"""paper_gate_tally.py — codified paper-tier gate tally (card 095db104).

Gate (owner ruling 2026-11-17T10:37Z, operationalized): scan trials.jsonl
rows with status=completed; a row QUALIFIES iff

    (>= MIN_POS_WINDOWS of the 5 walk-forward windows have pnl > 0,
     costed) AND trades_per_year >= MIN_TPY

with owner-ruling defaults MIN_POS_WINDOWS=2, TOTAL_WINDOWS=5, MIN_TPY=240.
Both floors are overridable via --min-positive-windows / --min-tpy.

Input: one or more trials.jsonl roots (each root is one "wave"; trial files
are located by recursive glob under each root). Inputs are opened READ-ONLY;
the script writes exactly one output artifact (--out) and prints a per-wave
summary to stdout.

Output profiles codify the two 2026-11-17 reference artifacts (behavioral
spec, cross-validated by the consolidated retally's own validation block):

  * --profile wave3        -> schema wave3_paper_gate_retally_v1
              (data/bqes2/wave3-paper-gate-retally-2026-11-17.json:
               per-symbol/tf presentation, tpy rounded to 1 decimal)
  * --profile consolidated -> schema consolidated_paper_gate_retally_v1
              (data/bqes2/consolidated-paper-gate-retally-2026-11-17.json:
               per-wave evidence + combined qualifier table sorted by
               costed mean_pf descending)

Schema-drift detection: every status=completed row must carry the
fanout_trial_row_v1 fields the gate evaluates (identity, 5 windows each
with numeric pnl, numeric trades_per_year, aggregated mean_sharpe/mean_pf).
Any drift BLOCKS the whole wave (tallyable=false + blocked-wave record with
per-row evidence); the script never guesses or partially tallies a
drifted wave.

Carried narrative (consolidated profile only): the per-wave notes, funnel
expectations, smoke_decisions and exclusions in the consolidated reference
are hand-authored audit narrative from the 2026-11-17 session (provenance
cited inline); they document non-tallyable artifacts OUTSIDE the input
roots and funnel-report cross-checks that are not derivable from
trials.jsonl. They are carried verbatim from the reference artifact
(consistent with its own audit citations); the gate arithmetic itself is
fully re-derived from the inputs.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

TRIAL_SCHEMA = "fanout_trial_row_v1"
TOTAL_WINDOWS = 5
DEFAULT_MIN_POS_WINDOWS = 2
DEFAULT_MIN_TPY = 240.0

GATE_TEXT = {
    "wave3": (
        "paper-tier (owner ruling 2026-11-17T10:37Z): >=2/5 windows pnl>0 "
        "(costed) AND >=20 trades/month (>=240/yr)"
    ),
    "consolidated": (
        "paper-tier (owner ruling 2026-11-17T10:37Z): status=completed AND "
        ">=2/5 windows pnl>0 (costed) AND trades_per_year >= 240"
    ),
}

# ---------------------------------------------------------------------------
# Carried audit narrative (consolidated profile). Source: consolidated
# paper-gate re-tally, 2026-11-17 audit session (Ava; card 095db104 notes).
# Non-derivable from trials.jsonl: funnel-report expectations and narrative
# for artifacts OUTSIDE the tally roots. Gate arithmetic is NOT carried.
# ---------------------------------------------------------------------------
WAVE_ANNOTATIONS = {
    "wave3_laneB": {
        "expected_completed_from_funnel": 64,
        "notes": (
            "Lane B EURUSD+GBPUSD seed20261117B; already tallied in "
            "reference artifact (carried + re-derived for validation). "
            "Includes probe dirs eurusd_m15_trimprobe (80x killed_tier0) "
            "and eurusd_m30_statscrash_probe (no trials.jsonl) - both "
            "contribute 0 completed."
        ),
    },
    "wave3_laneA": {
        "expected_completed_from_funnel": 7,
        "notes": (
            "Lane A XAUUSD+USDJPY seed20261117A. Funnel-cited path "
            "data/bqes2/wave3-laneA/ absent at MAIN checkout; found intact "
            "in service worktree wt/36b7e91f-service. Bounded hunt "
            "evidence: no /tmp/wave3*, no seed20261117A entries in "
            "data/hopper-queue/{done,failed} (15 files each, none "
            "matching), no wave3 worktrees in wt/ or git worktree list."
        ),
    },
    "wave1": {
        "expected_completed_from_funnel": 13,
        "notes": (
            "Factory wave-1 sweep (card c74c5e03, 2026-11-16): artifact "
            "path named in /tmp/ayumi-factory-wave1-funnel.md.20261116 "
            "repro section; present only in service worktree."
        ),
    },
    "wave2": {
        "expected_completed_from_funnel": 41,
        "notes": (
            "Factory wave-2 sweep (card c74c5e03 follow-on): artifact path "
            "named in docs/reports/factory-wave2-funnel.md; present only in "
            "service worktree wt/36b7e91f-service (absent at main)."
        ),
    },
}

SMOKE_DECISIONS = [
    {
        "wave": "m30_smoke",
        "included": False,
        "reason": "row count 0 != funnel-reported 6 cells; mapping unconfirmed",
        "rows_seen": 0,
        "per_dir": {},
        "notes": (
            "M30 smoke: dir name matches card 211aed5f (named in wave-2 "
            "funnel as the M30 derivation data-lane card); expected 6 cells "
            "per wave-3 funnel cumulative."
        ),
    },
    {
        "wave": "g6_seed_smoke",
        "included": False,
        "reason": "row count 0 != funnel-reported 12 cells; mapping unconfirmed",
        "rows_seen": 0,
        "per_dir": {},
        "notes": (
            "G6 seed smoke: expected 12 cells per wave-3 funnel cumulative; "
            "candidate dir named g6-tournament-eurusd-seed20261117 (naming "
            "not verbatim in funnel)."
        ),
    },
]

EXCLUSIONS = [
    {
        "item": "data/bqes2/wave1-mirror.tgz",
        "excluded": True,
        "reason": (
            "NOT the factory wave-1 sweep: tarball holds sprint "
            "2026-10-26-strategy-production (card "
            "323564c1-752e-4bb6-a12f-b50e28e34348, generated 2026-10-27, 51 "
            "fanout_candidate_v1 candidates). Also untallyable under this "
            "gate: tar -tzf shows ZERO */trials.jsonl paths, and a full "
            "sample candidate JSON contains no trades_per_year-like key "
            "anywhere (regex per_year|tpy|annualiz). Per-window costed pnl "
            "exists (cost_model.applied=true, trades_costed==trades_wf) but "
            "the tpy>=240 leg is unevaluable - blocked-with-evidence rather "
            "than approximated."
        ),
        "evidence": (
            "tar -tzf count=55 entries, 0 trials.jsonl; candidate schema "
            "keys listed; regex tpy-hit count=0"
        ),
    },
    {
        "item": "wave-2.5 mini-sweep",
        "excluded": True,
        "reason": (
            "No artifact path named in "
            "factory-wave1/wave2/wave3 funnel reports; per directive only "
            "trivially-locatable-from-reports artifact dirs are included. "
            "Wave-3 funnel cumulative reports it as 20 cells with 0 "
            "survivors, so exclusion has zero qualifier impact."
        ),
        "evidence": (
            "docs/reports/factory-wave2-funnel.md and "
            "docs/reports/factory-wave3-funnel.md name no path for wave-2.5 "
            "artifacts"
        ),
    },
    {
        "item": (
            "M30 smoke "
            "(wt/36b7e91f-service/data/bqes2/2026-11-17-m30-lane-smoke-211aed5f)"
        ),
        "excluded": True,
        "reason": (
            "No trials.jsonl present under the dir (0 rows vs 6 cells "
            "reported in wave-3 funnel cumulative); cannot gate-tally. "
            "Funnel reports name no artifact path for the M30 smoke."
        ),
        "evidence": "glob */trials.jsonl under dir returned empty",
    },
    {
        "item": (
            "G6 seed smoke (wt/36b7e91f-service/data/bqes2/"
            "2026-11-17-033832-g6-tournament-eurusd-seed20261117)"
        ),
        "excluded": True,
        "reason": (
            "No trials.jsonl present under the dir (0 rows vs 12 cells "
            "reported in wave-3 funnel cumulative); dir naming "
            "('g6-tournament') also not verbatim in any funnel report, so "
            "mapping unconfirmed. Funnel reports name no artifact path for "
            "the G6 seed smoke."
        ),
        "evidence": "glob */trials.jsonl under dir returned empty",
    },
]


# ---------------------------------------------------------------------------
# Gate primitives
# ---------------------------------------------------------------------------
def row_identity(r: dict) -> dict:
    return {
        "candidate_id": r.get("candidate_id"),
        "symbol": r.get("symbol"),
        "tf": r.get("timeframe"),
        "family": r.get("family"),
    }


def drift_issues(r: dict, path: Path, lineno: int) -> list[dict]:
    """Return schema-drift issue records for one status=completed row."""
    issues: list[dict] = []
    where = {"path": str(path), "line": lineno}

    def add(issue: str, evidence: dict) -> None:
        rec = dict(where)
        rec["issue"] = issue
        rec["evidence"] = evidence
        if r.get("candidate_id") is not None:
            rec["candidate_id"] = r.get("candidate_id")
        issues.append(rec)

    if r.get("schema") != TRIAL_SCHEMA:
        add("unknown row schema", {"observed": r.get("schema"),
                                   "expected": TRIAL_SCHEMA})
    for f in ("candidate_id", "symbol", "timeframe", "family"):
        if r.get(f) is None:
            add("missing identity field", {"field": f})
    windows = r.get("windows")
    if not isinstance(windows, list) or len(windows) != TOTAL_WINDOWS:
        add("windows missing or wrong count",
            {"observed": None if windows is None else len(windows),
             "expected": TOTAL_WINDOWS})
    else:
        bad = [i for i, w in enumerate(windows)
               if not isinstance(w, dict) or not isinstance(w.get("pnl"),
                                                            (int, float))]
        if bad:
            add("window pnl missing or non-numeric", {"window_idx": bad})
    tpy = r.get("trades_per_year")
    if not isinstance(tpy, (int, float)):
        add("trades_per_year missing or non-numeric",
            {"observed": tpy})
    agg = r.get("aggregated")
    if not isinstance(agg, dict):
        add("aggregated block missing", {"observed": type(agg).__name__})
    else:
        for f in ("mean_sharpe", "mean_pf"):
            if not isinstance(agg.get(f), (int, float)):
                add("aggregated field missing or non-numeric",
                    {"field": f, "observed": agg.get(f)})
    return issues


def qualifies(r: dict, min_pos: int, min_tpy: float) -> tuple[bool, int, int]:
    """Gate decision + (wins, total) for one clean completed row."""
    windows = r["windows"]
    wins = sum(1 for w in windows if w["pnl"] > 0)
    total = len(windows)
    tpy = r["trades_per_year"]
    return (wins >= min_pos and tpy >= min_tpy), wins, total


def qualifier_row(r: dict, wave: str | None, tpy_round: int | None) -> dict:
    row = row_identity(r)
    tpy = r["trades_per_year"]
    if tpy_round is not None:
        tpy = round(tpy, tpy_round)
    agg = r["aggregated"]
    row.update({
        "wins": sum(1 for w in r["windows"] if w["pnl"] > 0),
        "total": len(r["windows"]),
        "tpy": tpy,
        "mean_sharpe": agg["mean_sharpe"],
        "mean_pf": agg["mean_pf"],
    })
    if wave is not None:
        row["wave"] = wave
    return row


# ---------------------------------------------------------------------------
# Wave scanning
# ---------------------------------------------------------------------------
def scan_wave(name: str, root: Path, min_pos: int, min_tpy: float,
              tpy_round: int | None) -> dict:
    """Scan one root; returns wave record + qualifiers (never guesses on
    drift: a drifted wave is blocked whole, with per-row evidence)."""
    files = sorted(p for p in root.rglob("trials.jsonl"))
    issues: list[dict] = []
    per_dir_counts: dict[str, Counter] = {}
    per_dir_cost: dict[str, dict] = {}
    completed_total = 0
    quals: list[dict] = []

    for f in files:
        d = f.parent
        dir_key = d.name
        counts = per_dir_counts.setdefault(dir_key, Counter())
        for i, line in enumerate(f.read_text().splitlines()):
            if not line.strip():
                continue
            r = json.loads(line)
            counts[r.get("status")] += 1
            if r.get("status") != "completed":
                continue
            completed_total += 1
            issues.extend(drift_issues(r, f, i + 1))
        # cost evidence from run_summary.json (funnel.cost_model_applied)
        rs = d / "run_summary.json"
        applied = None
        if rs.exists():
            try:
                applied = json.loads(rs.read_text()).get("funnel", {})\
                    .get("cost_model_applied")
            except (json.JSONDecodeError, OSError):
                applied = None
        per_dir_cost[dir_key] = applied

    if issues:
        # Blocked wave: evidence only, no tallied numbers.
        rec = {
            "wave": name,
            "source_path": str(root.resolve()),
            "tallyable": False,
            "completed_runs_seen": completed_total,
            "schema_issues": issues,
            "notes": (
                "BLOCKED: schema drift detected; wave excluded from gate "
                "tally (blocked-with-evidence, never guessed)."
            ),
        }
        return {"record": rec, "quals": [], "blocked": True,
                "completed_runs": completed_total,
                "per_symbol_tf": {}}

    cost_evidence = [
        {"dir": d, "completed": per_dir_counts[d].get("completed", 0),
         "cost_model_applied": per_dir_cost[d]}
        for d in sorted(per_dir_counts)
    ]
    # status keys in first-seen (encounter) order, dirs sorted
    per_dir_status = {
        d: dict(per_dir_counts[d]) for d in sorted(per_dir_counts)
    }
    for f in files:
        for i, line in enumerate(f.read_text().splitlines()):
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("status") != "completed":
                continue
            ok, _w, _t = qualifies(r, min_pos, min_tpy)
            if ok:
                quals.append(qualifier_row(r, None, tpy_round))

    per_symbol_tf: dict[str, dict] = {}
    for f in files:
        for line in f.read_text().splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("status") == "completed":
                key = f"{r.get('symbol')} {r.get('timeframe')}"
                cell = per_symbol_tf.setdefault(
                    key, {"completed": 0, "qual": 0})
                cell["completed"] += 1
                ok, _w, _t = qualifies(r, min_pos, min_tpy)
                if ok:
                    cell["qual"] += 1
    per_symbol_tf = {k: per_symbol_tf[k] for k in sorted(per_symbol_tf)}

    ann = WAVE_ANNOTATIONS.get(name, {})
    expected = ann.get("expected_completed_from_funnel", completed_total)
    rec = {
        "wave": name,
        "source_path": str(root.resolve()),
        "completed_runs": completed_total,
        "expected_completed_from_funnel": expected,
        "funnel_match": expected == completed_total,
        "qualifiers": len(quals),
        "tallyable": True,
        "cost_evidence": cost_evidence,
        "per_dir_status_counts": per_dir_status,
        "schema_issues": [],
        "notes": ann.get("notes", ""),
    }
    return {"record": rec, "quals": quals, "blocked": False,
            "completed_runs": completed_total,
            "per_symbol_tf": per_symbol_tf}


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------
def build_wave3(waves: list[dict], args) -> dict:
    completed = sum(w["completed_runs"] for w in waves)
    quals = [q for w in waves for q in w["quals"]]
    merged: dict[str, dict] = {}
    for w in waves:
        for k, v in w["per_symbol_tf"].items():
            cell = merged.setdefault(k, {"completed": 0, "qual": 0})
            cell["completed"] += v["completed"]
            cell["qual"] += v["qual"]
    return {
        "schema": "wave3_paper_gate_retally_v1",
        "generated_utc": args.generated_utc,
        "gate": args.gate_text or GATE_TEXT["wave3"],
        "roots": [str(p) for p in args.roots],
        "completed_runs": completed,
        "qualifiers": quals,
        "per_symbol_tf": {k: merged[k] for k in sorted(merged)},
    }


def build_consolidated(waves: list[dict], args) -> dict:
    quals: list[dict] = []
    for w in waves:
        for q in w["quals"]:
            row = dict(q)
            row["wave"] = w["record"]["wave"]
            quals.append(row)
    quals.sort(key=lambda r: -r["mean_pf"])  # stable: preserves scan order on ties

    validation = None
    if args.validate_against:
        ref = json.loads(Path(args.validate_against).read_text())
        ref_root = str(Path(ref["roots"][0]).resolve())
        ref_tail = Path(ref["roots"][0]).parts[-2:]
        laneb = next((w for w in waves
                      if w["record"]["source_path"] == ref_root
                      or Path(w["record"]["source_path"]).parts[-2:]
                      == ref_tail), None)
        ref_ids = {q["candidate_id"] for q in ref["qualifiers"]}
        got_ids = {q["candidate_id"] for q in (laneb["quals"] if laneb else [])}
        validation = {
            "reference_artifact": str(Path(args.validate_against).resolve()),
            "reference_completed": ref["completed_runs"],
            "reference_qualifiers": len(ref["qualifiers"]),
            "laneB_rederived_completed": (laneb["completed_runs"]
                                          if laneb else None),
            "laneB_qualifier_ids_match_reference": bool(laneb)
            and ref_ids == got_ids,
        }

    blocked = [
        {"wave": w["record"]["wave"],
         "source_path": w["record"]["source_path"],
         "schema_issues": w["record"]["schema_issues"]}
        for w in waves if w["blocked"]
    ]
    out = {
        "schema": "consolidated_paper_gate_retally_v1",
        "generated_utc": args.generated_utc,
        "gate": args.gate_text or GATE_TEXT["consolidated"],
    }
    if validation is not None:
        out["validation"] = validation
    out.update({
        "waves": [w["record"] for w in waves],
        "combined_total_qualifiers": len(quals),
        "combined_qualifiers_sorted_by_mean_pf_desc": quals,
        "blocked_waves": blocked,
        "smoke_decisions": SMOKE_DECISIONS,
        "exclusions": EXCLUSIONS,
    })
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Paper-tier gate tally over trials.jsonl roots "
                    "(owner ruling 2026-11-17T10:37Z).")
    ap.add_argument("roots", nargs="*", help="trials.jsonl root directories")
    ap.add_argument("--wave", action="append", default=[], metavar="NAME=PATH",
                    help="named wave root (repeatable, ordered)")
    ap.add_argument("--profile", choices=sorted(GATE_TEXT),
                    default="consolidated")
    ap.add_argument("--out", required=True, help="output tally JSON path")
    ap.add_argument("--generated-utc",
                    default=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"))
    ap.add_argument("--gate-text", default=None,
                    help="override gate description string")
    ap.add_argument("--min-positive-windows", type=int,
                    default=DEFAULT_MIN_POS_WINDOWS)
    ap.add_argument("--min-tpy", type=float, default=DEFAULT_MIN_TPY)
    ap.add_argument("--validate-against", default=None,
                    help="wave3 reference artifact for the validation block "
                         "(consolidated profile)")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    wave_specs: list[tuple[str, Path]] = []
    for spec in args.wave:
        name, _, path = spec.partition("=")
        if not (name and path):
            print(f"error: --wave expects NAME=PATH, got {spec!r}",
                  file=sys.stderr)
            return 2
        wave_specs.append((name, Path(path)))
    wave_specs.extend((Path(p).name, Path(p)) for p in args.roots)
    if not wave_specs:
        print("error: no input roots", file=sys.stderr)
        return 2

    min_pos, min_tpy = args.min_positive_windows, args.min_tpy
    tpy_round = 1 if args.profile == "wave3" else None
    scanned = [scan_wave(n, p, min_pos, min_tpy, tpy_round)
               for n, p in wave_specs]

    if args.profile == "wave3":
        out = build_wave3(scanned, args)
    else:
        out = build_consolidated(scanned, args)

    out_path = Path(args.out)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.write_text(json.dumps(out, indent=1))
    tmp.replace(out_path)

    for w in scanned:
        rec = w["record"]
        if w["blocked"]:
            print(f"wave {rec['wave']}: BLOCKED "
                  f"({len(rec['schema_issues'])} schema issue(s))")
        else:
            print(f"wave {rec['wave']}: completed_runs={rec['completed_runs']} "
                  f"qualifiers={rec['qualifiers']}")
    total_completed = sum(w["completed_runs"] for w in scanned)
    total_quals = sum(len(w["quals"]) for w in scanned)
    print(f"total completed_runs={total_completed} qualifiers={total_quals}")
    print(f"tally -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
