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
import hashlib
import json
import os
import subprocess
import sys
import uuid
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


#: guard-removal hook for the AC7 guard matrix ONLY (never set in
#: production): True enforces the exclusive archive collision refusal.
_ENFORCE_ARCHIVE_EXCLUSIVE = True


def validate_instruction(instruction_card: str | None,
                         instruction_note: str | None) -> tuple[str, str]:
    """Card 600e2823 Scope 1: a full canonical UUID and a non-empty note
    are REQUIRED TOGETHER before any authorized replay or write. Returns
    the (card, note) pair; raises ReRecordRefused naming the defect."""
    if (instruction_card is None) != (instruction_note is None):
        raise ReRecordRefused(
            "--instruction-card and --instruction-note are REQUIRED "
            "TOGETHER for an authorized second re-record — refusing a "
            "half-specified instruction")
    if instruction_card is None or instruction_note is None:
        raise ReRecordRefused(
            "the authorized second re-record requires both --instruction-card "
            "(full UUID) and --instruction-note (non-empty text)")
    card = instruction_card.strip()
    try:
        parsed = uuid.UUID(card)
    except ValueError:
        raise ReRecordRefused(
            f"--instruction-card is not a parsable UUID: {card!r} — "
            "refusing before any replay or write") from None
    if str(parsed) != card or len(card) != 36:
        raise ReRecordRefused(
            f"--instruction-card must be the canonical full UUID form "
            f"(xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx), got {card!r}")
    note = instruction_note.strip()
    if not note:
        raise ReRecordRefused(
            "--instruction-note must be non-empty — refusing before any "
            "replay or write")
    return card, note


def archive_path_for(manifest_path: Path) -> Path:
    """The exclusive archive path for the superseded v2 record (a sibling
    of the manifest, never inside a data-folder mutation beyond creation
    on the authorized path itself)."""
    manifest_path = Path(manifest_path)
    return manifest_path.with_name(manifest_path.stem + ".archive-1.json")


def _git_dirty_code_path(repo_root: Path) -> str | None:
    """Card 600e2823 Scope 2(b): the first changed TRACKED file under
    scripts/ or src/ per `git status --porcelain`, or None if clean
    (untracked ?? lines do not count)."""
    out = subprocess.run(  # noqa: S603 — fixed argv, no user input
        ["git", "-C", str(repo_root), "status", "--porcelain"],  # noqa: S607
        capture_output=True, text=True)
    if out.returncode != 0:
        raise ReRecordRefused(
            f"git status failed in {repo_root}: {out.stderr.strip()} — "
            "refusing an authorized re-record without a clean-tree proof")
    for line in out.stdout.splitlines():
        status, path = line[:2], line[3:].strip()
        if status == "??":
            continue
        if path.startswith(("scripts/", "src/")):
            return path
    return None


def _code_commit(repo_root: Path) -> str:
    """HEAD of the checkout at record time (Scope 3 provenance)."""
    out = subprocess.run(  # noqa: S603 — fixed argv, no user input
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],  # noqa: S607
        capture_output=True, text=True)
    if out.returncode != 0:
        raise ReRecordRefused(
            f"git rev-parse HEAD failed in {repo_root}: {out.stderr.strip()}")
    return out.stdout.strip()


def _create_archive_exclusive(current_path: Path, archive_path: Path) -> str:
    """Card 600e2823 Scope 2(d): create the archive EXCLUSIVELY as a
    byte-identical copy of the current manifest; fsync; read back; compare
    sha256. Returns the archive digest. The existence check + O_EXCL make
    the archive exclusive (a second run refuses before this runs)."""
    raw = current_path.read_bytes()
    fd = os.open(archive_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    read_back = archive_path.read_bytes()
    if read_back != raw:
        raise ReRecordRefused(
            f"archive read-back at {archive_path} is not byte-identical to "
            "the superseded manifest — refusing (verify-what-you-wrote)")
    return hashlib.sha256(read_back).hexdigest()


def load_superseded_record(manifest_path: Path,
                           instruction_card: str | None = None,
                           instruction_note: str | None = None
                           ) -> dict[str, Any]:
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
        if instruction_card is None and instruction_note is None:
            raise ReRecordRefused(
                f"anchor manifest at {manifest_path} is ALREADY v2 "
                f"(recorded {payload.get('created_at_utc')}) — the re-record "
                "is one-shot under the owner decision; a further re-record "
                "requires a new defect-card instruction passed as "
                "--instruction-card + --instruction-note (never re-pin "
                "in-cycle)")
        validate_instruction(instruction_card, instruction_note)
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
                       instruction_card: str | None = None,
                       instruction_note: str | None = None,
                       archive_path: str | None = None,
                       archive_sha256: str | None = None,
                       code_commit: str | None = None,
                       now: datetime | None = None) -> dict[str, Any]:
    """Assemble the v2 manifest from the fresh evidence (pure; boundary +
    first-record evidence carried over from the superseded record and
    re-proven by ``build_manifest_v2``). On the authorized second path
    (card 600e2823) the instruction + archive + geometry provenance of
    Scope 3 is carried inside the hashed body."""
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
    if superseded.get("schema") == AS.MANIFEST_SCHEMA_V2:
        re_record_evidence.update({
            "supersession_count": 2,
            "instruction_card": instruction_card,
            "instruction_note": instruction_note,
            "archive_path": archive_path,
            "archive_sha256": archive_sha256,
            "code_commit": code_commit,
            "geometry": AS.live_geometry(),
        })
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
                  dry_run: bool = False,
                  instruction_card: str | None = None,
                  instruction_note: str | None = None,
                  archive_path: Path | None = None,
                  git_status_fn: Callable[[Path], str | None] | None = None,
                  ) -> dict[str, Any]:
    """Execute the re-record end-to-end and return the summary. With
    ``replay_fn`` injected (tests) the heavy replays are skipped; the
    real path runs ``AR.run`` twice (determinism gate).

    Authorized second re-record (card 600e2823): when the target manifest
    is already v2, BOTH --instruction-card (full UUID) and
    --instruction-note (non-empty) are required; then, in order: the
    archive must not exist (refused before any replay/write), the tracked
    code under scripts/ or src/ must be clean, the double replay runs,
    the archive is created exclusively + verified byte-identical, and
    only then is the new manifest assembled + written as today."""
    manifest_out = Path(manifest_out)
    run_dir_base = Path(run_dir_base)
    current_path = (Path(current_manifest_path) if current_manifest_path
                    else manifest_out)
    card, note = validate_instruction(instruction_card, instruction_note) \
        if (instruction_card is not None or instruction_note is not None) \
        else (None, None)
    superseded = load_superseded_record(
        current_path, instruction_card=instruction_card,
        instruction_note=instruction_note)
    authorized = superseded.get("schema") == AS.MANIFEST_SCHEMA_V2
    archive_digest: str | None = None
    apath: Path | None = None
    commit: str | None = None
    if authorized:
        repo_root = Path(__file__).resolve().parents[2]
        apath = Path(archive_path) if archive_path else archive_path_for(
            current_path)
        # (a) the archive is exclusive and refused BEFORE any replay/write
        if apath.exists() and _ENFORCE_ARCHIVE_EXCLUSIVE:
            raise ReRecordRefused(
                f"archive already exists at {apath} — a supersession-2 "
                "re-record refuses an already-archived manifest (the "
                "archive is exclusive; a further re-record needs a new "
                "instruction)")
        # (b) tracked code under scripts/ or src/ must be clean
        dirty = (git_status_fn or _git_dirty_code_path)(repo_root)
        if dirty:
            raise ReRecordRefused(
                f"tracked code under scripts/ or src/ is dirty ({dirty!r}) "
                "— refusing an authorized re-record over an unclean tree "
                "(card 600e2823 Scope 2b)")
    report_a, report_b = deterministic_double_replay(
        run_dir_base, live_db=live_db, replay_fn=replay_fn)
    if authorized:
        # (d) exclusive byte-identical archive, fsynced + read back
        assert apath is not None  # always set on the authorized path above
        commit = _code_commit(repo_root)
        archive_digest = _create_archive_exclusive(current_path, apath)
    payload = assemble_re_record(
        superseded=superseded, report_a=report_a, report_b=report_b,
        run_dir_base=run_dir_base, now=now,
        instruction_card=card, instruction_note=note,
        archive_path=str(apath) if apath else None,
        archive_sha256=archive_digest,
        code_commit=commit)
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
    ap.add_argument("--instruction-card", default=None,
                    help="AUTHORIZED SECOND RE-RECORD ONLY (card 600e2823): "
                         "the defect-card instruction UUID, canonical full "
                         "form; REQUIRED TOGETHER with --instruction-note "
                         "when the target manifest is already v2")
    ap.add_argument("--instruction-note", default=None,
                    help="AUTHORIZED SECOND RE-RECORD ONLY: the non-empty "
                         "instruction text; REQUIRED TOGETHER with "
                         "--instruction-card")
    args = ap.parse_args(argv)
    try:
        summary = run_re_record(manifest_out=Path(args.manifest_out),
                                run_dir_base=Path(args.run_dir),
                                live_db=args.live_db,
                                dry_run=args.dry_run,
                                instruction_card=args.instruction_card,
                                instruction_note=args.instruction_note)
    except (ReRecordRefused, AS.AnchorSetError) as exc:
        print(f"[re-record] REFUSED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
