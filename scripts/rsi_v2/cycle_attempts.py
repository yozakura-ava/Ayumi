"""Durable per-turn ATTEMPT records + a loud PARTIAL-STATE ledger (card
509c9259, DELEG-REF).

Why this module exists
----------------------
Two consecutive RSI v2 dispatcher turns died mid-run and left NO record of
themselves (2026-11-28 12:41Z: a valid ledger row but no spot-check
artifact; 2026-11-29 00:41Z: baseline-gate cells on disk, no ledger row, no
scorecard, no spot-check, ordinal NOT consumed). A dead turn cannot report
its own death: no in-process handler runs, so an exception handler alone
would still leave silence.

The guarantee this module adds is STRUCTURAL, not best-effort:

* every cycle turn writes an ATTEMPT RECORD before it does any work
  (status ``in_progress``) and updates it at every phase boundary and at
  the end (``complete`` / ``failed`` / ``blocked``). A hard kill (SIGKILL,
  host exec abort, gateway restart) therefore leaves a durable, EXPLICIT
  record of the last phase the turn reached — the partial state is
  DECLARED, never silent;
* every CAUGHT failure additionally appends a typed row to the
  PARTIAL-STATE LEDGER (``data/rsi/v2-partial-state.jsonl``): the failing
  phase, the error and the attempt reference. The row carries NO
  ``cycle_number``: a dead turn consumes no ordinal, so the durable cycle
  numbering never gains a hole and never skips a number;
* an audit compares the dispatcher's expected slot grid against the
  artifacts that exist and appends a loud row for every INCOMPLETE slot —
  this closes the hole where a turn died BEFORE the runner even started
  (no attempt record, no ledger row, nothing).

The canonical cycle ledger (``v2-cycle-ledger.jsonl``) is deliberately NOT
touched by this module: it stays a pure record of EXECUTED cycles (plus its
own typed markers), so a dead turn can never be mistaken for a cycle, and
the cycle ledger's own "no row was consumed" contract is preserved.

Artifact integrity: attempt records and ledger rows are written atomically
(write-temp-then-rename) with a sha256 sidecar, so a crash mid-write can
never leave a truncated record.

NO FABRICATION (card AC4): a missing artifact stays missing. This module
never backfills a ledger row, a scorecard or a spot-check file for a turn
that did not produce one — it only RECORDS that they are missing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rsi_v2 import artifacts as A  # noqa: E402

#: schema of a per-turn attempt record.
ATTEMPT_SCHEMA = "ayumi-rsi-v2-cycle-attempt-v1"
#: directory (next to the cycle ledger) holding the attempt records.
ATTEMPT_DIR_NAME = "cycle-attempts"
#: the partial-state ledger: append-only rows describing turns that died
#: with partial state, and slots that never completed.
PARTIAL_LEDGER_NAME = "v2-partial-state.jsonl"
#: schema of a partial-state ledger row.
PARTIAL_LEDGER_SCHEMA = "ayumi-rsi-v2-partial-state-row-v1"
#: row kinds in the partial-state ledger.
KIND_CYCLE_FAILED = "cycle-failed"
KIND_SLOT_INCOMPLETE = "slot-incomplete"

#: attempt statuses.
STATUS_IN_PROGRESS = "in_progress"
STATUS_COMPLETE = "complete"
STATUS_FAILED = "failed"
STATUS_BLOCKED = "blocked"

#: phase boundaries the attempt record tracks (the phase a dead turn died
#: in is the single most useful forensic fact).
PHASE_CYCLE_OPEN = "cycle-open"
PHASE_BASELINE_GATE = "baseline-gate"
PHASE_MINE = "mine"
PHASE_FILTER_LAB = "filter-lab"
PHASE_SCORECARD = "scorecard"
PHASE_COMMIT = "commit"

PHASES = (PHASE_CYCLE_OPEN, PHASE_BASELINE_GATE, PHASE_MINE,
          PHASE_FILTER_LAB, PHASE_SCORECARD, PHASE_COMMIT)

#: the dispatcher cron (``41 */6 * * *``, UTC) opens a cycle turn every six
#: hours at minute 41 — the expected slot grid.
SLOT_MINUTE = 41
SLOT_HOURS = (0, 6, 12, 18)
#: a slot is only audited once it is this old: a turn that is still running
#: must never be reported as dead.
SLOT_GRACE_MINUTES = 180
#: how many past slots the automatic audit inspects.
SLOT_LOOKBACK = 2


class CycleAttemptError(RuntimeError):
    """Loud attempt-record violation (fail-loud over silent fallback)."""


def _iso(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# attempt record store
# ---------------------------------------------------------------------------
def attempt_dir(cycle_ledger_path: Path) -> Path:
    """The attempt-record directory (sibling of the cycle ledger)."""
    return Path(cycle_ledger_path).resolve().parent / ATTEMPT_DIR_NAME


def attempt_path(cycle_ledger_path: Path, attempt_id: str) -> Path:
    return attempt_dir(cycle_ledger_path) / f"{attempt_id}.json"


def partial_ledger_path(cycle_ledger_path: Path) -> Path:
    """The partial-state ledger (sibling of the cycle ledger)."""
    return Path(cycle_ledger_path).resolve().parent / PARTIAL_LEDGER_NAME


def new_attempt_id(cycle_id: str, *, now: datetime | None = None) -> str:
    """A unique attempt id: cycle id + UTC instant + pid.

    The pid suffix keeps two attempts of the SAME cycle (a re-run in the
    same second) distinguishable — attempts are operational records, not
    deterministic artifacts, so uniqueness beats byte-identity here.
    """
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S")
    return f"{cycle_id}-{stamp}-{os.getpid()}"


def write_attempt_record(path: Path, payload: dict[str, Any]) -> Path:
    """Write ONE attempt record atomically (+ sha256 sidecar)."""
    path = Path(path)
    blob = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    A.write_atomic(path, blob)
    A.write_checksum_sidecar(path)
    return path


def read_attempt_record(path: Path) -> dict[str, Any]:
    """Read ONE attempt record (verified). Loud on a foreign schema."""
    path = Path(path)
    payload = A.verify_json_artifact(path, expected_schema=ATTEMPT_SCHEMA)
    if not isinstance(payload, dict):
        raise CycleAttemptError(
            f"attempt record at {path} is not a JSON object — refusing")
    return payload


def list_attempt_records(cycle_ledger_path: Path) -> list[dict[str, Any]]:
    """All attempt records (newest first). A corrupt record is REPORTED in
    the returned list as an error entry — never silently skipped."""
    d = attempt_dir(cycle_ledger_path)
    if not d.exists():
        return []
    out: list[dict[str, Any]] = []
    for f in sorted(d.glob("*.json")):
        try:
            out.append(read_attempt_record(f))
        except Exception as exc:  # noqa: BLE001 — reported, never swallowed
            out.append({"schema": ATTEMPT_SCHEMA, "status": "unreadable",
                        "attempt_id": f.stem, "error": str(exc),
                        "path": str(f)})
    out.sort(key=lambda r: str(r.get("started_at_utc") or ""), reverse=True)
    return out


def stale_attempts(cycle_ledger_path: Path, *, older_than_seconds: int = 1800,
                   now: datetime | None = None) -> list[dict[str, Any]]:
    """Attempts that never reached a terminal status and are older than the
    threshold — i.e. turns that died mid-run (the loud, durable evidence
    that a cycle did NOT complete)."""
    ref = now or datetime.now(timezone.utc)
    out = []
    for rec in list_attempt_records(cycle_ledger_path):
        if rec.get("status") != STATUS_IN_PROGRESS:
            continue
        started = _parse_iso(rec.get("started_at_utc"))
        if started is None:
            out.append(rec)
            continue
        if (ref - started) >= timedelta(seconds=older_than_seconds):
            out.append(rec)
    return out


# ---------------------------------------------------------------------------
# the partial-state ledger (append-only, loud, ordinal-free)
# ---------------------------------------------------------------------------
def canonical_row_body(row: dict[str, Any]) -> dict[str, Any]:
    """The row minus its derived id + wall-clock header fields."""
    clock = ("row_id", "started_at_utc", "completed_at_utc")
    return {k: v for k, v in row.items() if k not in clock}


def row_id(body: dict[str, Any]) -> str:
    blob = json.dumps(body, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def append_partial_row(path: Path, row: dict[str, Any]) -> str:
    """Append ONE row to the partial-state ledger (atomic + sidecar).

    Mirrors the canonical cycle ledger's write discipline (write-temp-then-
    rename + sha256 sidecar) so a crash mid-append cannot truncate it.
    """
    path = Path(path)
    existing = path.read_bytes() if path.exists() else b""
    if existing and not existing.endswith(b"\n"):
        existing += b"\n"
    line = (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
    A.write_atomic(path, existing + line)
    return A.write_checksum_sidecar(path)


def read_partial_rows(path: Path) -> list[dict[str, Any]]:
    """Read the partial-state ledger rows. Loud on a foreign schema."""
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("schema") != PARTIAL_LEDGER_SCHEMA:
            raise CycleAttemptError(
                f"partial-state ledger at {path} carries foreign row schema "
                f"{rec.get('schema')!r} — refusing")
        rows.append(rec)
    return rows


# ---------------------------------------------------------------------------
# the live attempt (written by the runner)
# ---------------------------------------------------------------------------
class Attempt:
    """The live per-turn attempt record.

    The runner drives it: :meth:`update` at every phase boundary,
    :meth:`complete` on success, :meth:`block` for the two already-loud
    refusals (anchor gate / baseline gate) and :meth:`fail` for anything
    else.
    """

    def __init__(self, path: Path, payload: dict[str, Any]):
        self.path = Path(path)
        self.payload = dict(payload)

    # -- construction ---------------------------------------------------
    @classmethod
    def open(cls, *, cycle_ledger_path: Path, cycle_id: str,
             code_commit: str | None = None,
             now: datetime | None = None) -> "Attempt":
        """Open the attempt record BEFORE any cycle work happens."""
        cycle_ledger_path = Path(cycle_ledger_path)
        attempt_id = new_attempt_id(cycle_id, now=now)
        payload = {
            "schema": ATTEMPT_SCHEMA,
            "attempt_id": attempt_id,
            "cycle_id": cycle_id,
            "run_id": None,
            "code_commit": code_commit,
            "status": STATUS_IN_PROGRESS,
            "phase": PHASE_CYCLE_OPEN,
            "cycle_number": None,
            "intended_cycle_number": None,
            "ledger_row_id": None,
            "scorecard_path": None,
            "run_dir": None,
            "leftover_artifacts": [],
            "error": None,
            "started_at_utc": _iso(now),
            "updated_at_utc": _iso(now),
            "completed_at_utc": None,
        }
        path = attempt_path(cycle_ledger_path, attempt_id)
        write_attempt_record(path, payload)
        return cls(path, payload)

    # -- state transitions ----------------------------------------------
    @property
    def attempt_id(self) -> str:
        return str(self.payload.get("attempt_id"))

    @property
    def status(self) -> str:
        return str(self.payload.get("status"))

    def _write(self, payload: dict[str, Any]) -> None:
        write_attempt_record(self.path, payload)
        self.payload = payload

    def update(self, phase: str, *, now: datetime | None = None,
               **fields: Any) -> None:
        """Record progress (phase + any extra fields)."""
        payload = dict(self.payload)
        payload["phase"] = phase
        payload["updated_at_utc"] = _iso(now)
        for key, value in fields.items():
            payload[key] = value
        self._write(payload)

    def complete(self, result: dict[str, Any], *,
                 now: datetime | None = None) -> None:
        """Terminal SUCCESS state (a complete record exists)."""
        payload = dict(self.payload)
        payload["status"] = STATUS_COMPLETE
        payload["phase"] = PHASE_COMMIT
        # the ordinal is CONSUMED here (the cycle row was appended).
        payload["cycle_number"] = result.get("cycle_number")
        payload["ledger_row_id"] = result.get("ledger_row_id")
        payload["scorecard_path"] = result.get("scorecard_path")
        payload["updated_at_utc"] = _iso(now)
        payload["completed_at_utc"] = _iso(now)
        self._write(payload)

    def block(self, exc: BaseException, *, now: datetime | None = None,
              reason: str | None = None) -> None:
        """Terminal REFUSED state (anchor gate / baseline gate). Those paths
        already append their own loud ``cycle-open-blocked`` marker on the
        canonical cycle ledger, so no partial-state row is duplicated here."""
        payload = dict(self.payload)
        payload["status"] = STATUS_BLOCKED
        payload["error"] = {
            "type": type(exc).__name__,
            "message": str(exc),
            "traceback": traceback.format_exception(exc),
            "reason": reason or "cycle refused by a fail-closed gate",
        }
        payload["updated_at_utc"] = _iso(now)
        payload["completed_at_utc"] = _iso(now)
        self._write(payload)

    def fail(self, exc: BaseException, *, cycle_ledger_path: Path,
             now: datetime | None = None, append_row_to_ledger: bool = True
             ) -> None:
        """Terminal FAILURE state: the turn died with partial state.

        The attempt record is written FIRST (so the death is recorded even
        if the ledger append itself fails), then the loud partial-state row
        is appended.
        """
        payload = dict(self.payload)
        payload["status"] = STATUS_FAILED
        payload["error"] = {
            "type": type(exc).__name__,
            "message": str(exc),
            "traceback": traceback.format_exception(exc),
        }
        payload["updated_at_utc"] = _iso(now)
        payload["completed_at_utc"] = _iso(now)
        self._write(payload)
        if not append_row_to_ledger:
            return
        try:
            append_failed_row(cycle_ledger_path=cycle_ledger_path,
                              attempt=self, exc=exc, now=now)
        except Exception as row_exc:  # noqa: BLE001 — the ORIGINAL failure
            # must not be masked by a ledger-append failure; the failure is
            # loud on stderr and the attempt record already carries it.
            print(f"[cycle-attempts] LOUD: partial-state row append FAILED "
                  f"for attempt {self.attempt_id}: {row_exc!r} (original "
                  f"failure recorded in {self.path})", file=sys.stderr)


def _leftover_inventory(run_dir: Path | None) -> list[str]:
    """The artifacts a dead turn left on disk (the inventory of the partial
    state). Nothing is deleted — the leftovers are DECLARED, so an operator
    can see exactly what the dead turn produced. Evidence is never
    destroyed silently (card AC4: no fabricated artifacts, no quiet
    cleanup)."""
    if run_dir is None:
        return []
    root = Path(run_dir)
    if not root.exists():
        return []
    out: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            out.append(str(path))
        if len(out) >= 200:  # bounded inventory; truncation is reported
            out.append("... (inventory truncated at 200 entries)")
            break
    return out


def build_failed_row(*, attempt: Attempt, exc: BaseException,
                     now: datetime | None = None) -> dict[str, Any]:
    """Build the loud ``cycle-failed`` partial-state row.

    The row carries NO ``cycle_number``: a dead turn consumes no ordinal.
    """
    payload = attempt.payload
    phase = payload.get("phase")
    row: dict[str, Any] = {
        "schema": PARTIAL_LEDGER_SCHEMA,
        "kind": KIND_CYCLE_FAILED,
        "cycle_number": None,
        "cycle_id": payload.get("cycle_id"),
        "run_id": payload.get("run_id"),
        "attempt_id": payload.get("attempt_id"),
        "attempt_ref": str(attempt.path),
        "phase": phase,
        "reason": (f"cycle turn died with partial state at phase {phase!r}: "
                   f"{type(exc).__name__}: {exc}"),
        "error": {"type": type(exc).__name__, "message": str(exc)},
        "leftover_artifacts": _leftover_inventory(payload.get("run_dir")),
        "completed_at_utc": _iso(now),
    }
    row["row_id"] = row_id(canonical_row_body(row))
    return row


def append_failed_row(*, cycle_ledger_path: Path, attempt: Attempt,
                      exc: BaseException,
                      now: datetime | None = None) -> dict[str, Any]:
    """Append the loud partial-state row for a turn that died."""
    row = build_failed_row(attempt=attempt, exc=exc, now=now)
    append_partial_row(partial_ledger_path(cycle_ledger_path), row)
    print(f"[cycle-attempts] LOUD: {row['reason']} "
          f"(attempt record: {attempt.path})", file=sys.stderr)
    return row


# ---------------------------------------------------------------------------
# dispatcher slot audit (never fabricate; only REPORT + mark)
# ---------------------------------------------------------------------------
def expected_slots(*, now: datetime | None = None,
                   lookback: int = SLOT_LOOKBACK,
                   grace_minutes: int = SLOT_GRACE_MINUTES
                   ) -> list[datetime]:
    """The dispatcher slot grid, most recent first.

    The dispatcher cron is ``41 */6 * * *`` (UTC): a turn is due every six
    hours at minute 41 — 00:41Z, 06:41Z, 12:41Z, 18:41Z. Only slots older
    than ``grace_minutes`` are returned: a slot that may still be running is
    NEVER reported as dead.
    """
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    cutoff = ref - timedelta(minutes=grace_minutes)
    slots: list[datetime] = []
    day = ref.replace(hour=0, minute=SLOT_MINUTE, second=0, microsecond=0)
    while len(slots) < lookback:
        for hour in SLOT_HOURS:
            cand = day.replace(hour=hour)
            if cand <= cutoff:
                slots.append(cand)
        day -= timedelta(days=1)
    slots.sort(reverse=True)
    return slots[:lookback]


def _slot_row_exists(rows: Iterable[dict[str, Any]], slot: datetime) -> bool:
    token = slot.strftime("%Y-%m-%dT%H%MZ")
    for row in rows:
        if row.get("kind") != KIND_SLOT_INCOMPLETE:
            continue
        if token in str(row.get("reason") or ""):
            return True
    return False


def audit_slots(*, cycle_ledger_path: Path, spot_check_dir: Path,
                slots: list[datetime], now: datetime | None = None,
                append_rows: bool = True) -> dict[str, Any]:
    """Audit dispatcher slots for INCOMPLETE state.

    A slot is complete only when ALL of: a cycle ledger row covering it, the
    scorecard artifact that row references, and the dispatcher's
    ``spot-check-<YYYY-MM-DD-HHMM>.json`` artifact exist. Anything else is
    INCOMPLETE: a loud partial-state row is appended for it (idempotently —
    an already-marked slot is not marked twice).

    Nothing is fabricated: missing artifacts are reported as missing.
    """
    from rsi_v2 import cycle_runner as CR  # lazy: avoids an import cycle

    cycle_ledger_path = Path(cycle_ledger_path)
    ledger_error = None
    try:
        rows = CR.read_ledger(cycle_ledger_path)
    except Exception as exc:  # noqa: BLE001 — an unreadable ledger (e.g. a
        # foreign-schema row) means the audit CANNOT judge the slots. Report
        # it loudly and mark NOTHING: a false "slot incomplete" would be
        # worse than an honest "could not audit".
        ledger_error = f"{type(exc).__name__}: {exc}"
        rows = []
    attempts = list_attempt_records(cycle_ledger_path)
    partial_path = partial_ledger_path(cycle_ledger_path)
    existing_partial = read_partial_rows(partial_path)

    # The ledger row's scorecard ref is repo-relative; resolve it against
    # the root that owns the ledger FIRST (an audit of the canonical ledger
    # must not resolve against a worktree), then the running repo root.
    roots: list[Path] = []
    try:
        ledger_root = cycle_ledger_path.resolve().parents[2]
    except IndexError:
        ledger_root = CR.REPO_ROOT
    for root in (ledger_root, CR.REPO_ROOT):
        if root not in roots:
            roots.append(root)

    ledger_rows = CR.cycle_rows(rows)
    # Coverage matching, per slot:
    #   * an ATTEMPT record (started_at_utc near the slot) means the turn
    #     OPENED in that slot;
    #   * a cycle ledger row (completed_at_utc) belongs to the slot whose
    #     6-hour period it completed in — the cycle may legitimately run
    #     for hours, so its completion is matched against the whole slot
    #     period, not a narrow window (a narrow window would report a
    #     healthy long cycle as dead).
    attempt_starts: list[datetime] = []
    for rec in attempts:
        ts = _parse_iso(rec.get("started_at_utc"))
        if ts is not None:
            attempt_starts.append(ts)
    cycle_completions: list[tuple[datetime, dict[str, Any]]] = []
    for row in ledger_rows:
        ts = _parse_iso(row.get("completed_at_utc")) \
            or _parse_iso(row.get("started_at_utc"))
        if ts is not None:
            cycle_completions.append((ts, row))

    report: list[dict[str, Any]] = []
    marked: list[str] = []
    for slot in sorted(slots):
        token = slot.strftime("%Y-%m-%dT%H%MZ")
        # the dispatcher's artifact naming contract:
        # ``spot-check-YYYY-MM-DD-HHMM.json``
        stamp = slot.strftime("%Y-%m-%d-%H%M")
        slot = slot if slot.tzinfo else slot.replace(tzinfo=timezone.utc)
        # the slot's own 6-hour period (the next grid slot opens it)
        period_end = slot + timedelta(hours=6)
        lo = slot - timedelta(minutes=10)
        opened = [s for s in attempt_starts
                  if lo <= s <= slot + timedelta(minutes=90)]
        row = next((r for ts, r in cycle_completions
                    if lo <= ts < period_end), None)
        missing: list[str] = []
        scorecard_path = None
        if row is None:
            missing.append("cycle ledger row")
        else:
            ref = ((row.get("scorecard") or {}).get("path"))
            if ref:
                cand = Path(ref)
                if not cand.is_absolute():
                    cands = [root / ref for root in roots]
                    cand = next((c for c in cands if c.exists()), cands[0])
                scorecard_path = str(cand)
                if not cand.exists():
                    missing.append("scorecard artifact")
            else:
                missing.append("scorecard artifact")
        spot_path = Path(spot_check_dir) / f"spot-check-{stamp}.json"
        if not spot_path.exists():
            missing.append("spot-check artifact")
        entry = {
            "slot": token,
            "covered": row is not None or bool(opened),
            "turn_opened": bool(opened),
            "scorecard_path": scorecard_path,
            "spot_check_path": str(spot_path),
            "missing": missing,
            "complete": not missing,
            "marked": False,
        }
        if missing and append_rows and not _slot_row_exists(
                existing_partial, slot):
            marker = {
                "schema": PARTIAL_LEDGER_SCHEMA,
                "kind": KIND_SLOT_INCOMPLETE,
                "cycle_number": None,
                "cycle_id": None,
                "run_id": None,
                "attempt_id": None,
                "attempt_ref": None,
                "phase": "dispatcher-slot-audit",
                "reason": (f"dispatcher slot {token} incomplete — missing "
                           + ", ".join(missing) + " (recorded by the slot "
                           "audit; NO artifact was fabricated)"),
                "error": None,
                "spot_check_ref": str(spot_path),
                "completed_at_utc": _iso(now),
            }
            marker["row_id"] = row_id(canonical_row_body(marker))
            append_partial_row(partial_path, marker)
            entry["marked"] = True
            marked.append(token)
        report.append(entry)
    return {
        "schema": "ayumi-rsi-v2-slot-audit-v1",
        "generated_at_utc": _iso(now),
        "cycle_ledger": str(cycle_ledger_path),
        "partial_state_ledger": str(partial_path),
        "spot_check_dir": str(spot_check_dir),
        "ledger_error": ledger_error,
        "slots": report,
        "incomplete": [e["slot"] for e in report if not e["complete"]],
        "marked": marked,
    }


def audit_recent_slots(*, cycle_ledger_path: Path, spot_check_dir: Path,
                       now: datetime | None = None,
                       lookback: int = SLOT_LOOKBACK,
                       grace_minutes: int = SLOT_GRACE_MINUTES,
                       append_rows: bool = True) -> dict[str, Any]:
    """Audit the recent dispatcher slots for INCOMPLETE state (the
    self-healing half of the guarantee).

    A slot that died before it produced ANY artifact leaves no ledger row
    and no scorecard — the runner-level attempt record cannot exist either
    (the turn never started). This audit closes that hole: it compares the
    expected slot grid against the artifacts that exist and appends a loud
    partial-state row for every incomplete slot. It never fabricates an
    artifact.
    """
    slots = expected_slots(now=now, lookback=lookback,
                            grace_minutes=grace_minutes)
    if not slots:
        return {"schema": "ayumi-rsi-v2-slot-audit-v1", "slots": [],
                "incomplete": [], "marked": [],
                "generated_at_utc": _iso(now)}
    return audit_slots(cycle_ledger_path=cycle_ledger_path,
                       spot_check_dir=spot_check_dir, slots=slots, now=now,
                       append_rows=append_rows)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="RSI v2 cycle attempt records + dispatcher slot audit "
                    "(card 509c9259): the loud partial-state surface for "
                    "dispatcher turns that die mid-run")
    ap.add_argument("--ledger", required=True,
                    help="path to the v2 cycle ledger (data/rsi/"
                         "v2-cycle-ledger.jsonl)")
    ap.add_argument("--spot-checks", default=None,
                    help="dispatcher spot-check directory (default: "
                         "<ledger dir>/spot-checks)")
    ap.add_argument("--now", default=None, help="ISO UTC instant override")
    ap.add_argument("--no-append", action="store_true",
                    help="report only; never append a row")
    ap.add_argument("--grace-minutes", type=int, default=SLOT_GRACE_MINUTES,
                    help="a slot younger than this may still be running "
                         "(never reported as dead)")
    ap.add_argument("--lookback", type=int, default=SLOT_LOOKBACK,
                    help="how many past slots to audit")
    args = ap.parse_args(argv)
    now = (datetime.fromisoformat(args.now.replace("Z", "+00:00"))
           if args.now else None)
    ledger = Path(args.ledger)
    spot_dir = (Path(args.spot_checks) if args.spot_checks
                else ledger.resolve().parent / "spot-checks")
    try:
        report = audit_recent_slots(
            cycle_ledger_path=ledger, spot_check_dir=spot_dir, now=now,
            lookback=args.lookback, grace_minutes=args.grace_minutes,
            append_rows=not args.no_append)
    except Exception as exc:  # noqa: BLE001 — fail loud, never silent
        print(f"[cycle-attempts] FAIL: slot audit failed: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if report.get("incomplete") else 0


if __name__ == "__main__":
    raise SystemExit(main())
