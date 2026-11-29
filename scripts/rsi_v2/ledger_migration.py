#!/usr/bin/env python3
"""ledger_migration.py — one-shot quarantine migration for the v2 cycle
ledger (card 91dfe6c0-dc7d-4e7c-b788-487d1012cf00, DELEG-REF).

Unblocks ``scripts/rsi_v2/cycle_runner.py``, fail-closed since
2026-11-25T06:41Z on foreign-schema hand-authored rows in
``data/rsi/v2-cycle-ledger.jsonl`` (``cycle_runner.read_ledger`` refuses any
row whose ``schema`` is not ``ayumi-v2-cycle-runner-row-v1``).

DESIGN — quarantine-with-provenance (builder judgment, Rin review):
* The runner stays strict: ``cycle_runner.py`` is NOT modified.
* Every foreign row is moved VERBATIM (byte-for-byte, original order) to
  ``v2-cycle-ledger.foreign-archive.jsonl`` behind a provenance header row;
  nothing is dropped, rewritten, or re-typed.
* The canonical ledger is rewritten to carry one typed provenance-pointer
  row per quarantined row (schema ``ayumi-v2-cycle-runner-row-v1``, kind
  ``foreign-row-quarantined``, ``cycle_number: null`` — consumes NO ordinal)
  plus any retained valid rows in original order.
* Why quarantine instead of up-convert: the foreign rows are hand-authored
  pre-runner status notes / spot-checker failure markers / a research
  verdict — none is a runner event, so the runner's typed row kinds have no
  honest target. Up-converting would mislabel them or invent new kinds
  inside the runner's own ledger; quarantine preserves every byte and keeps
  the ledger purely runner-authored going forward.

DATA SAFETY (card contract):
* ``--dry-run`` (default): prints the full plan — per-row transforms,
  before/after counts, archive layout — and writes NOTHING.
* ``--apply``: refuses outright if the backup or the archive already exists
  (never clobber either); writes the backup byte-for-byte BEFORE any
  mutation; never deletes the backup.
* Per-row integrity: each quarantined line's sha256 is recorded on its
  pointer row; ``--verify`` re-checks both sides (ledger validity, archive
  provenance, per-row digests, checksum sidecars where present).
* The b4-pilot-verdict NO-GO row (card 385e6261-5184-4208-90b3-3a7eff629200)
  stays queryable: its pointer row carries card + verdict + report ref +
  archive line; the archive keeps the original row verbatim.

Canonical-root-only (HR61): the ledger is UNTRACKED live data — run this
against the canonical checkout only (worktrees do not carry it).

Usage:
  python3 scripts/rsi_v2/ledger_migration.py --ledger <path>            # dry-run
  python3 scripts/rsi_v2/ledger_migration.py --ledger <path> --apply    # migrate
  python3 scripts/rsi_v2/ledger_migration.py --ledger <path> --verify   # re-check

Exit codes: 0 ok, 1 validation failure, 2 guard refusal.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rsi_v2 import artifacts as A  # noqa: E402

#: mirrors cycle_runner.CYCLE_LEDGER_SCHEMA — duplicated here so this tool
#: stays import-light (cycle_runner pulls the whole MINE/FILTER/SCORECARD
#: graph). test_ledger_migration.py cross-checks the two constants.
RUNNER_SCHEMA = "ayumi-v2-cycle-runner-row-v1"
#: archive file carries its own schema (it is NOT a runner ledger).
ARCHIVE_SCHEMA = "ayumi-v2-cycle-ledger-foreign-archive-v1"
#: pointer-row kind on the canonical ledger (informational marker; the
#: runner's strictness contract is the ``schema`` field, unchanged).
KIND_POINTER = "foreign-row-quarantined"
#: mirrors cycle_runner.ROW_CLOCK_FIELDS (row_id excludes wall clock).
ROW_CLOCK_FIELDS = ("row_id", "started_at_utc", "completed_at_utc")

DELEG_REF = "91dfe6c0-dc7d-4e7c-b788-487d1012cf00"
CARD_ID = "91dfe6c0-dc7d-4e7c-b788-487d1012cf00"
#: the NO-GO verdict row that must remain queryable (card notes).
B4_QUERY_CARD = "385e6261-5184-4208-90b3-3a7eff629200"

DEFAULT_LEDGER = Path("data/rsi/v2-cycle-ledger.jsonl")


class MigrationRefused(RuntimeError):
    """Guard refusal (existing backup/archive, missing ledger, no-op)."""


class MigrationValidationError(RuntimeError):
    """Post-migration or --verify validation failure."""


def _iso(now: datetime | None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_body(row: dict[str, Any]) -> dict[str, Any]:
    """Mirrors cycle_runner.canonical_row_body (derived id + clock out)."""
    return {k: v for k, v in row.items() if k not in ROW_CLOCK_FIELDS}


def _row_id(body: dict[str, Any]) -> str:
    blob = json.dumps(body, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


# ---------------------------------------------------------------------------
# classification + planning
# ---------------------------------------------------------------------------
def read_raw_lines(path: Path) -> list[str]:
    """Non-empty lines of the ledger (read_ledger skips blanks the same
    way; blank-line positions do not affect classification)."""
    text = Path(path).read_text(encoding="utf-8")
    return [ln for ln in text.splitlines() if ln.strip()]


def classify_line(line: str) -> tuple[dict[str, Any] | None, str | None]:
    """(parsed_record, foreign_reason). ``record`` is None when the line is
    not parseable JSON at all; ``foreign_reason`` is None iff the row
    carries the runner schema (read_ledger's exact contract)."""
    try:
        rec = json.loads(line)
    except ValueError as exc:
        return None, f"unparseable JSON: {exc}"
    if not isinstance(rec, dict):
        return None, f"row is {type(rec).__name__}, not a JSON object"
    schema = rec.get("schema")
    if schema != RUNNER_SCHEMA:
        return rec, f"foreign row schema {schema!r} (runner requires {RUNNER_SCHEMA!r})"
    return rec, None


def plan(ledger_path: Path, archive_ref: str) -> dict[str, Any]:
    """Classify every row and return the migration plan (no I/O effects
    beyond reading the ledger)."""
    lines = read_raw_lines(ledger_path)
    foreign: list[dict[str, Any]] = []
    retained: list[dict[str, Any]] = []
    for idx, line in enumerate(lines, start=1):
        rec, reason = classify_line(line)
        entry = {
            "line": line,
            "original_line": idx,
            "original_sha256": hashlib.sha256(line.encode("utf-8")).hexdigest(),
            "foreign_reason": reason,
            "archive_line": idx + 1,  # +1: archive line 1 is the header
            "record": rec,
            "summary": _summary_of(rec),
        }
        (foreign if reason else retained).append(entry)
    return {
        "ledger_ref": str(ledger_path),
        "archive_ref": archive_ref,
        "original_line_count": len(lines),
        "foreign_count": len(foreign),
        "retained_count": len(retained),
        "foreign_rows": foreign,
        "retained_rows": retained,
        "retained_lines": [e["line"] for e in retained],
    }


def _summary_of(rec: dict[str, Any] | None) -> dict[str, Any]:
    """Queryability subset carried on the pointer row (original values
    verbatim; the archive holds the full row)."""
    if rec is None:
        return {}
    keys = ("ts", "phase", "card", "verdict", "report", "note")
    return {k: rec[k] for k in keys if k in rec}


# ---------------------------------------------------------------------------
# artifact builders
# ---------------------------------------------------------------------------
def archive_header_row(p: dict[str, Any], original_sha: str,
                       backup_ref: str, now: datetime | None) -> dict[str, Any]:
    return {
        "schema": ARCHIVE_SCHEMA,
        "kind": "foreign-row-quarantine-archive",
        "deleg_ref": DELEG_REF,
        "card_id": CARD_ID,
        "created_utc": _iso(now),
        "tool": "scripts/rsi_v2/ledger_migration.py",
        "original_ledger_ref": p["ledger_ref"],
        "original_ledger_sha256": original_sha,
        "original_line_count": p["original_line_count"],
        "quarantined_line_count": p["foreign_count"],
        "retained_line_count": p["retained_count"],
        "backup_ref": backup_ref,
        "note": ("rows below are byte-verbatim quarantined originals in "
                 "original order (retained valid rows are NOT archived); "
                 "archive line N = original line N-1; queryability pointers "
                 "live in the canonical ledger (kind foreign-row-quarantined)"),
    }


def pointer_row(entry: dict[str, Any], p: dict[str, Any],
                archive_sha: str, backup_ref: str,
                now: datetime | None) -> dict[str, Any]:
    rec = entry["record"]
    row: dict[str, Any] = {
        "schema": RUNNER_SCHEMA,
        "kind": KIND_POINTER,
        "reason": (
            f"quarantined hand-authored row ({entry['foreign_reason']}) to "
            f"{p['archive_ref']} line {entry['archive_line']} — card "
            f"{CARD_ID} ledger migration; runner strictness unchanged; "
            f"byte-verbatim original preserved (sha256 {entry['original_sha256'][:12]}…)"),
        "cycle_number": None,
        "cycle_3": False,
        "manifest_ref": None,
        "manifest_sha256": None,
        "summary": entry["summary"],
        "quarantine": {
            "deleg_ref": DELEG_REF,
            "card_id": CARD_ID,
            "archive_ref": p["archive_ref"],
            "archive_sha256": archive_sha,
            "archive_line": entry["archive_line"],
            "original_line": entry["original_line"],
            "original_schema": (rec or {}).get("schema"),
            "original_sha256": entry["original_sha256"],
            "original_keys": sorted(rec.keys()) if isinstance(rec, dict) else [],
            "backup_ref": backup_ref,
            "migrated_at_utc": _iso(now),
        },
        "completed_at_utc": _iso(now),
    }
    row["row_id"] = _row_id(_canonical_body(row))
    return row


# ---------------------------------------------------------------------------
# verification
# ---------------------------------------------------------------------------
def validate_ledger(path: Path) -> list[str]:
    """read_ledger's contract, locally: every non-empty line must carry the
    runner schema (returns the list of violations; empty == valid)."""
    errors: list[str] = []
    for idx, line in enumerate(read_raw_lines(path), start=1):
        _, reason = classify_line(line)
        if reason:
            errors.append(f"line {idx}: {reason}")
    return errors


def _check_sidecar(path: Path, problems: list[str]) -> None:
    sidecar = Path(str(path) + ".sha256")
    if not sidecar.exists():
        problems.append(f"{path.name}: no checksum sidecar (unverified)")
        return
    recorded = sidecar.read_text(encoding="utf-8").split()[0]
    actual = A.sha256_file(path)
    if recorded != actual:
        problems.append(
            f"{path.name}: sidecar checksum mismatch (sidecar={recorded[:12]}… "
            f"actual={actual[:12]}…)")


def verify_migration(ledger_path: Path, archive_path: Path) -> dict[str, Any]:
    """Post-migration / --verify check: ledger valid, archive provenance
    intact, pointer rows ↔ archive rows 1:1 by per-line sha256, b4 verdict
    queryable, checksum sidecars match. Raises MigrationValidationError."""
    problems: list[str] = []
    _check_sidecar(ledger_path, problems)
    _check_sidecar(archive_path, problems)

    ledger_errors = validate_ledger(ledger_path)
    problems.extend(f"ledger {e}" for e in ledger_errors)

    raw = Path(archive_path).read_text(encoding="utf-8")
    lines = raw.splitlines()
    if not lines:
        raise MigrationValidationError(f"{archive_path}: empty archive")
    try:
        header = json.loads(lines[0])
    except ValueError as exc:
        raise MigrationValidationError(
            f"{archive_path}: archive header unparseable: {exc}") from exc
    if header.get("schema") != ARCHIVE_SCHEMA:
        problems.append(f"archive header schema {header.get('schema')!r} "
                        f"(expected {ARCHIVE_SCHEMA!r})")
    if header.get("deleg_ref") != DELEG_REF:
        problems.append("archive header deleg_ref mismatch")
    body_lines = lines[1:]
    if len(body_lines) != int(header.get("quarantined_line_count", -1)):
        problems.append("archive body line count != header quarantined_line_count")

    pointer_rows = []
    for idx, line in enumerate(read_raw_lines(ledger_path), start=1):
        rec = json.loads(line)
        if rec.get("kind") == KIND_POINTER:
            pointer_rows.append((idx, rec))
    if len(pointer_rows) != int(header.get("quarantined_line_count", -1)):
        problems.append("pointer-row count != quarantined_line_count")

    b4_queryable = False
    for _, rec in pointer_rows:
        q = rec.get("quarantine") or {}
        a_line = q.get("archive_line")
        if not isinstance(a_line, int) or not (2 <= a_line <= len(lines)):
            problems.append(f"pointer row line {a_line!r}: bad archive_line")
            continue
        orig = body_lines[a_line - 2]
        digest = hashlib.sha256(orig.encode("utf-8")).hexdigest()
        if digest != q.get("original_sha256"):
            problems.append(
                f"archive line {a_line}: sha256 mismatch vs pointer "
                f"original_sha256 (information loss?)")
        summary = rec.get("summary") or {}
        if summary.get("card") == B4_QUERY_CARD and summary.get("verdict"):
            b4_queryable = True

    if not b4_queryable:
        problems.append(f"b4-pilot-verdict row ({B4_QUERY_CARD}) not queryable "
                        "via pointer rows")

    if problems:
        raise MigrationValidationError(
            "migration verification FAILED:\n- " + "\n- ".join(problems))
    return {
        "ledger_ref": str(ledger_path),
        "archive_ref": str(archive_path),
        "ledger_rows": len(read_raw_lines(ledger_path)),
        "pointer_rows": len(pointer_rows),
        "archived_rows": len(body_lines),
        "archive_sha256": A.sha256_file(archive_path),
        "b4_queryable": True,
    }


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------
def _print_plan(p: dict[str, Any]) -> None:
    print(f"[ledger-migration] plan for {p['ledger_ref']} (DELEG-REF {DELEG_REF})")
    print(f"  original lines: {p['original_line_count']}  "
          f"foreign: {p['foreign_count']}  retained(valid): {p['retained_count']}")
    for e in p["foreign_rows"]:
        rec = e["record"] or {}
        ident = rec.get("phase") or "<unparseable>"
        print(f"  line {e['original_line']}: {ident:<18} "
              f"{e['foreign_reason']}")
        print(f"      summary: {json.dumps(e['summary'], sort_keys=True)}")
        print(f"      -> archive line {e['archive_line']} (verbatim, "
              f"sha256 {e['original_sha256'][:12]}…); "
              f"pointer row carries summary keys "
              f"{sorted(e['summary'].keys()) or '[]'}")
    for e in p["retained_rows"]:
        print(f"  line {e['original_line']}: valid runner row — retained "
              f"in place")
    print(f"  new ledger: {p['foreign_count']} pointer rows + "
          f"{p['retained_count']} retained rows (runner-schema valid)")
    print(f"  archive: {p['archive_ref']} = provenance header + "
          f"{p['foreign_count']} verbatim originals")


def cmd_dry_run(args: argparse.Namespace) -> int:
    ledger = Path(args.ledger)
    if not ledger.exists():
        raise MigrationRefused(f"ledger missing: {ledger}")
    p = plan(ledger, args.archive_ref)
    _print_plan(p)
    print("[ledger-migration] DRY RUN — no files written")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    ledger = Path(args.ledger)
    archive = Path(args.archive)
    backup = Path(args.backup)
    if not ledger.exists():
        raise MigrationRefused(f"ledger missing: {ledger}")
    if backup.exists():
        raise MigrationRefused(
            f"backup already exists: {backup} — never overwrite a backup")
    if archive.exists():
        raise MigrationRefused(
            f"archive already exists: {archive} — never clobber an archive")
    now = _parse_now(args.now)
    p = plan(ledger, args.archive_ref)
    if p["foreign_count"] == 0:
        print("[ledger-migration] ledger already fully runner-schema valid — "
              "nothing to migrate")
        return 0
    _print_plan(p)

    original_bytes = ledger.read_bytes()
    original_sha = hashlib.sha256(original_bytes).hexdigest()
    backup_ref = backup.name

    # 1. backup byte-for-byte BEFORE any mutation (never deleted, never
    #    overwritten — guards above refuse when it exists).
    A.write_atomic(backup, original_bytes)
    backup_sha = A.write_checksum_sidecar(backup)

    # 2. archive: provenance header + byte-verbatim QUARANTINED lines only,
    #    in original order (retained valid rows never enter the archive).
    header = archive_header_row(p, original_sha, backup_ref, now)
    blob = (json.dumps(header, sort_keys=True) + "\n").encode("utf-8") \
        + "".join(e["line"] + "\n" for e in p["foreign_rows"]).encode("utf-8")
    A.write_atomic(archive, blob)
    archive_sha = A.write_checksum_sidecar(archive)

    # 3. canonical ledger: pointer row per quarantined row + retained rows
    #    in original order (atomic rewrite + sidecar).
    rows = [pointer_row(e, p, archive_sha, backup_ref, now)
            for e in p["foreign_rows"]]
    # retained valid rows keep their ORIGINAL bytes verbatim (no re-serialize).
    ledger_blob = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows) \
        + "".join(line + "\n" for line in p["retained_lines"])
    A.write_atomic(ledger, ledger_blob.encode("utf-8"))
    A.write_checksum_sidecar(ledger)

    # 4. post-verify (loud on any problem).
    result = verify_migration(ledger, archive)
    print("[ledger-migration] APPLIED — before/after:")
    print(f"  before: {p['original_line_count']} rows "
          f"({p['foreign_count']} foreign, {p['retained_count']} valid)")
    print(f"  after:  {result['ledger_rows']} rows "
          f"({result['pointer_rows']} pointer rows + "
          f"{result['archived_rows']} archived verbatim)")
    print(f"  backup: {backup} (sha256 {backup_sha[:12]}…) — retained")
    print(f"  archive: {archive} (sha256 {result['archive_sha256'][:12]}…)")
    print(f"  verification: PASS (b4-pilot-verdict {B4_QUERY_CARD[:8]} queryable)")
    print(json.dumps({
        "deleg_ref": DELEG_REF,
        "before_rows": p["original_line_count"],
        "after_rows": result["ledger_rows"],
        "quarantined": result["archived_rows"],
        "backup_sha256": backup_sha,
        "archive_sha256": result["archive_sha256"],
        "verify": "PASS",
    }, sort_keys=True))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    ledger = Path(args.ledger)
    archive = Path(args.archive)
    if not ledger.exists() or not archive.exists():
        raise MigrationRefused("verify needs both --ledger and --archive present")
    result = verify_migration(ledger, archive)
    print("[ledger-migration] VERIFY PASS")
    print(json.dumps(result, sort_keys=True))
    return 0


def _parse_now(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="v2 cycle-ledger foreign-row quarantine migration "
                    f"(card {CARD_ID[:8]}; DELEG-REF required on reports)")
    ap.add_argument("--ledger", default=str(DEFAULT_LEDGER),
                    help="canonical cycle ledger (UNTRACKED live data; "
                         "canonical root only)")
    ap.add_argument("--archive", default=None,
                    help="quarantine archive (default: alongside ledger, "
                         "v2-cycle-ledger.foreign-archive.jsonl)")
    ap.add_argument("--backup", default=None,
                    help="pre-migration backup (default: alongside ledger, "
                         "v2-cycle-ledger.pre-migration-backup.jsonl)")
    ap.add_argument("--archive-ref", default=None,
                    help="repo-relative ref recorded on pointer rows "
                         "(default: data/rsi/<archive basename>)")
    ap.add_argument("--apply", action="store_true",
                    help="perform the migration (default is dry-run)")
    ap.add_argument("--verify", action="store_true",
                    help="re-verify an applied migration (no writes)")
    ap.add_argument("--now", default=None,
                    help="ISO UTC instant override (deterministic tests)")
    args = ap.parse_args(argv)
    if args.apply and args.verify:
        ap.error("--apply and --verify are mutually exclusive")
    ledger_dir = Path(args.ledger).parent
    args.archive = args.archive or str(
        ledger_dir / "v2-cycle-ledger.foreign-archive.jsonl")
    args.backup = args.backup or str(
        ledger_dir / "v2-cycle-ledger.pre-migration-backup.jsonl")
    args.archive_ref = args.archive_ref or f"data/rsi/{Path(args.archive).name}"
    try:
        if args.verify:
            return cmd_verify(args)
        if args.apply:
            return cmd_apply(args)
        return cmd_dry_run(args)
    except MigrationRefused as exc:
        print(f"[ledger-migration] REFUSED: {exc}", file=sys.stderr)
        return 2
    except MigrationValidationError as exc:
        print(f"[ledger-migration] FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
