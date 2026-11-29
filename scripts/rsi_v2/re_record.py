"""re_record.py — the ONE out-of-cycle owner-gated v2 anchor re-record
(card 13068b42 AC2; owner decision A+D, Owner 2026-11-27 ~19:05Z).

The v2 baseline gate RED-blocked every cycle since 2026-11-26 0641Z
because a 0-tolerance compare sits over a growing OOS holdout. The owner
picked Option A+D: declared per-cell drift bands + tiered trade-hash
compare + ONE out-of-cycle re-record. This harness is the re-record's
ONLY execution path; the owner decision is its gate (never run in-cycle,
never twice without a new defect-card instruction — the one-shot guard
refuses a target manifest that is already v2).

What it does (in order):
  1. reads the CURRENT anchor manifest (the superseded v1 record) —
     refusing if it is already v2 (one-shot);
  2. runs the fresh-replay evidence pass: TWO independent replays of the
     8 anchor cells through the deterministic B1 machinery into separate
     artifact dirs — the recorded new evidence is accepted only when the
     two runs agree BIT-EXACTLY on every cell (all four aggregates +
     trade-set + prefix hashes): a baseline that does not deterministically
     reproduce must never be recorded (cycle-005-grade evidence). Each
     replay is ordinal-free and ledger-free BY CONSTRUCTION (the cycle
     ledger is only ever appended by the cycle runner; this harness
     never touches it);
  3. records the per-cell aggregates + trade-set/prefix hashes as
     ``baseline_cells``, with tiered declarations: IS cells tiered:false
     (bit-exact forever), OOS cells tiered:true with evidence-grounded
     drift bands (re-declare at each corpus freeze);
  4. assembles + intake-validates the v2 manifest (boundary + first-
     record evidence carried over from the superseded record and
     re-proven through the sustained-clean predicate; self-hash
     recomputed over the extended body) and writes it atomically +
     checksum sidecar, verify-what-you-wrote.

The builder executes this ONCE under the owner decision; the next
SCHEDULED cycle after merge is the AC3 evidence — this harness never
forces a cycle and never consumes an ordinal.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rsi_v2 import anchor_regression as AR  # noqa: E402
from rsi_v2 import anchor_set as AS  # noqa: E402
from rsi_v2 import b0_gate as B0  # noqa: E402
from rsi_v2.artifacts import (  # noqa: E402
    sha256_file,
    write_checksum_sidecar,
    write_json_atomic,
)

#: owner decision gating the ONE re-record (never re-run without a new
#: defect-card instruction — see the one-shot guard below).
OWNER_DECISION = ("Option A+D picked by Owner 2026-11-27 ~19:05Z "
                  "(ask_user; memo data/reports/"
                  "rsi-v2-baseline-decision-memo-2026-11-27.md; "
                  "supersedes the 0-tolerance framing that RED-blocked "
                  "7 consecutive v2 cycles 2026-11-26 0641Z..11-27 1841Z)")

#: evidence-grounded drift bands, declared per OOS cell at re-record
#: time. Grounding (decision memo T0 rows, re-read at the 7th RED cycle
#: 2026-11-27 1841Z): one corpus freeze moved the OOS window by +8 bars,
#: added +1 trade to dc-rsi (0 to the other three), flipped sq-vol
#: floats by exactly 1 ULP, and moved dc-rsi expR by 2.53e-4 / PF by
#: 5.4e-5 per appended trade. Bands = 2x the observed growth / 4x the
#: observed metric drift; the append-only prefix proof keeps any
#: rewritten-history RED intact. RE-DECLARE at each corpus freeze
#: (owner cadence per the memo).
DEFAULT_OOS_DECLARATIONS = {
    "tiered": True,
    "window": {"max_window_growth_bars": 16},
    "growth": {"max_new_trades": 2},
    "metric_tolerance": {"max_ulps": 4},
    "growth_metric_bands": {"expectancy_r_abs": 1e-3,
                            "profit_factor_abs": 1e-3},
}
#: IS cells stay bit-exact forever (AC1: no tolerances on IS).
DEFAULT_IS_DECLARATIONS = {"tiered": False}


class ReRecordRefused(RuntimeError):
    """A guard refused the re-record (fail-loud, never a silent skip)."""


def load_superseded_record(manifest_path: Path) -> dict[str, Any]:
    """Read the CURRENT manifest; refuse if it is already v2 (one-shot:
    a second re-record needs a NEW owner/defect-card decision)."""
    manifest_path = Path(manifest_path)
    if not manifest_path.exists():
        raise ReRecordRefused(
            f"no current anchor manifest at {manifest_path} — there is "
            "nothing to supersede; the v2 re-record upgrades an existing "
            "recorded chain")
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    if payload.get("schema") == AS.MANIFEST_SCHEMA_V2:
        raise ReRecordRefused(
            f"anchor manifest at {manifest_path} is ALREADY v2 "
            f"(recorded {payload.get('created_at_utc')}) — the re-record "
            "is one-shot under the owner decision; a further re-record "
            "requires a new defect-card instruction (never re-pin "
            "in-cycle)")
    return payload


def deterministic_double_replay(run_dir_base: Path,
                                live_db: str | None = None,
                                replay_fn: Callable[[Path], dict[str, Any]]
                                | None = None,
                                ) -> tuple[dict[str, Any], dict[str, Any]]:
    """The fresh-replay evidence pass: two independent replays into
    ``<base>-a`` / ``<base>-b``, then the bit-exact agreement gate over
    every anchor cell (aggregates + hashes). Returns (report_a,
    report_b); raises ReRecordRefused on any disagreement — a baseline
    that does not deterministically reproduce is never recorded."""
    if replay_fn is None:
        replay_fn = lambda d: AR.run(d, live_db=live_db)  # noqa: E731
    report_a = replay_fn(Path(str(run_dir_base) + "-a"))
    report_b = replay_fn(Path(str(run_dir_base) + "-b"))
    mismatches: list[str] = []
    for cid in sorted(B0.ANCHOR_CELL_IDS):
        va = report_a.get("cells", {}).get(cid)
        vb = report_b.get("cells", {}).get(cid)
        if not isinstance(va, dict) or not isinstance(vb, dict):
            mismatches.append(f"{cid}: missing verdict (a={va is not None}, "
                              f"b={vb is not None})")
            continue

        def _hash(v: dict[str, Any], key: str) -> Any:
            return (v.get(key) if v.get(key) is not None
                    else v.get("replayed", {}).get(key))
        for key in (*AR.GATE_METRICS, "trades_sha256",
                    "prefix_trades_sha256"):
            a = (_hash(va, key) if key in ("trades_sha256",
                                           "prefix_trades_sha256")
                 else va["replayed"].get(key))
            b = (_hash(vb, key) if key in ("trades_sha256",
                                           "prefix_trades_sha256")
                 else vb["replayed"].get(key))
            if AR.canonical_metric(a) != AR.canonical_metric(b):
                mismatches.append(f"{cid}.{key}: {a!r} != {b!r}")
    if mismatches:
        raise ReRecordRefused(
            "double-replay determinism FAILED — refusing to record a "
            "non-reproducible baseline: " + "; ".join(mismatches[:8]))
    return report_a, report_b


def build_baseline_cells(replay_report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Per-cell ``baseline_cells`` from the (determinism-proven) fresh
    replay report: recorded aggregates + trade-set/prefix hashes +
    windows + tier declarations."""
    cells: dict[str, dict[str, Any]] = {}
    for cid in sorted(B0.ANCHOR_CELL_IDS):
        verdict = replay_report.get("cells", {}).get(cid)
        if not isinstance(verdict, dict):
            raise ReRecordRefused(
                f"fresh replay report carries no verdict for anchor cell "
                f"{cid!r} — refusing a partial re-record")
        replayed = verdict["replayed"]
        sha = verdict.get("trades_sha256") or replayed.get("trades_sha256")
        prefix = (verdict.get("prefix_trades_sha256")
                  or replayed.get("prefix_trades_sha256"))
        if not sha or not prefix:
            raise ReRecordRefused(
                f"fresh replay for {cid!r} lacks trade-set/prefix hashes "
                "— refusing a re-record without the tiered-compare inputs")
        is_cell = cid.endswith("@IS")
        cells[cid] = {
            "recorded": {k: replayed[k] for k in AR.GATE_METRICS},
            "trades_sha256": sha,
            "prefix_trades_sha256": prefix,
            "row_count": verdict.get("row_count"),
            "window": {
                "start": verdict.get("window_start"),
                "end": verdict.get("window_end"),
                "bars_used": replayed["bars_used"],
                "bar_cap": 60000,
            },
            "declarations": (dict(DEFAULT_IS_DECLARATIONS) if is_cell
                             else json.loads(json.dumps(
                                 DEFAULT_OOS_DECLARATIONS))),
        }
    return cells


def assemble_re_record(*, superseded: dict[str, Any],
                       report_a: dict[str, Any], report_b: dict[str, Any],
                       run_dir_base: Path,
                       now: datetime | None = None) -> dict[str, Any]:
    """Assemble the v2 manifest from the fresh evidence (pure; boundary +
    first-record evidence carried over from the superseded record and
    re-proven by ``build_manifest_v2``)."""
    baseline_cells = build_baseline_cells(report_a)
    re_record_evidence = {
        "executed_at_utc": (now or datetime.now(timezone.utc)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
        "governance": OWNER_DECISION,
        "run_dir_a": f"{run_dir_base}-a",
        "run_dir_b": f"{run_dir_base}-b",
        "determinism": "double-replay bit-exact agreement on all 8 cells "
                       "(aggregates + trade-set + prefix hashes)",
        "supersedes_manifest_sha256": superseded.get("manifest_sha256"),
        "supersedes_schema": superseded.get("schema"),
        "replay_report_a_sha256": _report_digest(Path(str(run_dir_base) + "-a")),
        "replay_report_b_sha256": _report_digest(Path(str(run_dir_base) + "-b")),
    }
    return AS.build_manifest_v2(
        boundary_evidence=superseded.get("boundary_evidence"),
        first_record_evidence=superseded.get("first_record_evidence"),
        baseline_cells=baseline_cells,
        re_record_evidence=re_record_evidence,
        now=now)


def _report_digest(run_dir: Path) -> str:
    """sha256 of the replay's anchor_regression.json (evidence digest)."""
    path = Path(run_dir) / "anchor_regression.json"
    return sha256_file(path) if path.exists() else "missing"


def run_re_record(*, manifest_out: Path, run_dir_base: Path,
                  live_db: str | None = None,
                  current_manifest_path: Path | None = None,
                  replay_fn: Callable[[Path], dict[str, Any]] | None = None,
                  now: datetime | None = None,
                  dry_run: bool = False) -> dict[str, Any]:
    """Execute the re-record end-to-end and return the summary. With
    ``replay_fn`` injected (tests) the heavy replays are skipped; the
    real path runs ``AR.run`` twice (determinism gate)."""
    manifest_out = Path(manifest_out)
    run_dir_base = Path(run_dir_base)
    current_path = (Path(current_manifest_path) if current_manifest_path
                    else manifest_out)
    superseded = load_superseded_record(current_path)
    report_a, report_b = deterministic_double_replay(
        run_dir_base, live_db=live_db, replay_fn=replay_fn)
    payload = assemble_re_record(
        superseded=superseded, report_a=report_a, report_b=report_b,
        run_dir_base=run_dir_base, now=now)
    # intake-validate what we are about to write (never write an invalid
    # manifest — same verify-what-you-wrote discipline as the record CLI)
    AS.validate_manifest(payload)
    summary = {
        "manifest_sha256": payload["manifest_sha256"],
        "superseded_manifest_sha256": superseded.get("manifest_sha256"),
        "schema": payload["schema"],
        "manifest_out": str(manifest_out),
        "run_dir_a": f"{run_dir_base}-a",
        "run_dir_b": f"{run_dir_base}-b",
        "cells": {cid: {"old": _old_recorded(superseded, cid),
                        "new": payload["baseline_cells"][cid]["recorded"],
                        "trades_sha256":
                            payload["baseline_cells"][cid]["trades_sha256"],
                        "declarations":
                            payload["baseline_cells"][cid]["declarations"]}
                  for cid in sorted(payload["baseline_cells"])},
        "dry_run": dry_run,
    }
    if not dry_run:
        write_json_atomic(manifest_out, payload)
        write_checksum_sidecar(manifest_out)
        written = json.loads(manifest_out.read_text(encoding="utf-8"))
        if written["manifest_sha256"] != payload["manifest_sha256"]:
            raise ReRecordRefused(
                "read-back mismatch after manifest write — refusing "
                "(verify-what-you-wrote)")
    return summary


def _old_recorded(superseded: dict[str, Any], cid: str) -> dict[str, Any] | None:
    """The superseded record's per-cell values for ``cid`` (a v1 record
    carries none — its values lived in the cycle-003 review; the report
    then notes old=None)."""
    cells = superseded.get("baseline_cells")
    if isinstance(cells, dict):
        return (cells.get(cid) or {}).get("recorded")
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="the ONE out-of-cycle owner-gated v2 anchor re-record "
                    "(card 13068b42 AC2; never in-cycle, one-shot)")
    ap.add_argument("--manifest-out", required=True,
                    help="path of the anchor manifest to supersede+write "
                         "(the live runtime path)")
    ap.add_argument("--run-dir", required=True,
                    help="fresh replay artifact BASE dir — the harness "
                         "runs <base>-a and <base>-b (e.g. "
                         "runs/re-record/<stamp>)")
    ap.add_argument("--live-db", default=None,
                    help="live DuckDB path override (snapshot is "
                         "copy-then-read; default resolves the engine DB)")
    ap.add_argument("--dry-run", action="store_true",
                    help="assemble + validate + summarize; write nothing")
    args = ap.parse_args(argv)
    try:
        summary = run_re_record(manifest_out=Path(args.manifest_out),
                                run_dir_base=Path(args.run_dir),
                                live_db=args.live_db,
                                dry_run=args.dry_run)
    except (ReRecordRefused, AS.AnchorSetError) as exc:
        print(f"[re-record] REFUSED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
