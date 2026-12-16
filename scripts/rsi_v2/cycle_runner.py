#!/usr/bin/env python3
"""cycle_runner.py — B6-1 v2 cycle runner (card 217e0657, DELEG-REF).

Wires the landed v2 stages into ONE loop entry point (runbook §V2 CYCLE):
MINE (B2 ``mine.py``) → FILTER LAB (B3 ``convert.run_cycle``) → SCORECARD
(B5 landed pure builders), with durable monotonically-increasing cycle
numbering in an append-only ledger, and the REAL per-cycle
``meta_test_records`` feed into scorecard emission (B5-2 consumes records;
the records source is this runner per Rin 22edd02c r1 adjudication 2:
"Survival endpoint consumes a records input (B6/owner source)").

Cycle state: ``data/rsi/v2-cycle-ledger.jsonl`` — append-only, atomic
writes + sha256 sidecar (B1 artifact helpers), one row per executed cycle,
``cycle_number`` strictly monotonic across rows (never reused, never
overwritten). Typed marker rows (no ``cycle_number``) record cycle-open
blocks (m2 anchor gate) without consuming an ordinal.

Scorecard composition: the runner builds the cycle scorecard through the
LANDED B5 pure builders (``scorecard.build_scorecard`` / ``scorecard_id`` /
``write_scorecard``) — ``scorecard.py`` itself is NOT modified. The B3
``convert.run_cycle`` additive hook (card b97edb24) emits a provisional
scorecard (meta_test insufficient) at the canonical run path; the runner
then writes the FINAL scorecard — carrying the real ``meta_test_records``
for this cycle — to the same canonical path
(``<out_dir>/runs/<run_id>/scorecard.json``), atomically. A runner-side
composition failure leaves the provisional B5-1 artifact in place (honest,
never silent).

meta_test_records mapping (B3 ledger verdicts → RSI2-9 survival endpoint):
* ``CONVERTED``     → tested=True,  survived=True  (floors passed at first
  evaluation),
* ``NOT-CONVERTED`` → tested=True,  survived=False (floors failed at first
  evaluation),
* ``INERT`` / ``HALT`` → tested=False, survived=None (no floor outcome:
  no evaluation read / attempt blocked before a floor verdict).

Anti-average directive (runbook): every cycle declares one deliberately
divergent probe (``probe_what`` + ``probe_why``); the declaration is
recorded verbatim on the cycle ledger row — a cycle without a declared
probe is refused at the CLI (required args), never silently averaged.

Determinism (NFR-1, B2/B3 convention): ledger row + scorecard bodies are
env-free; the wall clock lives ONLY in ``*_at_utc`` header fields; derived
ids (``row_id``, ``scorecard_id``) hash the canonical body EXCLUDING those
headers — identical inputs reproduce identical ids and byte-identical
bodies with headers normalized. Pinned in tests/unit/rsi_v2/
test_cycle_runner.py.

Constraints (card): repo-side tooling only; NO trade-decision changes; NO
gate tuning inside a cycle; NO anchor recording (the anchor-record action
surface is orchestrator-run; m2 gates cycle-open on the v2-anchor-set
manifest fail-closed).
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import hashlib
import inspect
import io
import json
import os
import traceback
import subprocess
import sys

try:  # POSIX flock; guarded so non-POSIX import never breaks collection.
    import fcntl
except ImportError:  # pragma: no cover - platform-dependent
    fcntl = None  # type: ignore[assignment]
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rsi_v2 import anchor_set as AS  # noqa: E402
from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import conversion_ledger as CL  # noqa: E402
from rsi_v2 import cycle_attempts as CA  # noqa: E402
from rsi_v2 import (
    convert,  # noqa: E402
    ledger_v2,  # noqa: E402
    mine,  # noqa: E402
)
from rsi_v2 import metatest as MT  # noqa: E402
from rsi_v2 import scorecard as SC  # noqa: E402

#: cycle-ledger row schema (this runner owns the file; rows are typed).
CYCLE_LEDGER_SCHEMA = "ayumi-v2-cycle-runner-row-v1"
#: the executed-cycle row kind (carries cycle_number; consumes an ordinal).
KIND_CYCLE = "cycle"
#: a cycle-open blocked by the fail-closed anchor gate (no ordinal consumed).
KIND_BLOCKED = "cycle-open-blocked"
#: B6-2: one baseline-regression-gate verdict row per anchor cell (typed
#: marker, no ordinal consumed; append-only per cell per cycle).
KIND_GATE = "baseline-gate-verdict"
#: a cycle completed without its scorecard emission — LOUD failure state
#: (Rin r1 INFO-3: cycle 3 can never be skipped silently).
KIND_EMISSION_MISSING = "scorecard-emission-missing"
#: chain hand-off row (card ca88b010): an authorized supersession moved the
#: anchor manifest's hash on purpose; the anchor_set ``rechain`` action
#: appends exactly one such row through ``append_row`` under
#: ``ledger_append_lock``. Carries the runner schema (native row for
#: ledger_migration.classify_line); consumes NO cycle ordinal.
KIND_RECHAIN = "anchor-rechained"
#: wall-clock header fields — excluded from row_id (determinism, B2/B3
#: convention).
ROW_CLOCK_FIELDS = ("row_id", "started_at_utc", "completed_at_utc")

DEFAULT_CYCLE_LEDGER = REPO_ROOT / "data/rsi/v2-cycle-ledger.jsonl"
DEFAULT_CONVERSIONS_DIR = REPO_ROOT / "data/rsi/conversions"
DEFAULT_FINDINGS_STORE = REPO_ROOT / "data/rsi/findings-ledger-v2.jsonl"
DEFAULT_V1_FINDINGS = REPO_ROOT / "data/rsi/findings-ledger.json"
DEFAULT_REGISTRY = REPO_ROOT / "data/rsi/partition_registry.json"
DEFAULT_ANCHOR_MANIFEST = REPO_ROOT / "data/rsi/v2-anchor-set.json"


class CycleRunnerError(RuntimeError):
    """Loud runner violation (fail-loud over silent fallback)."""


class CycleRefused(CycleRunnerError):
    """The cycle was REFUSED before any work: an input/pre-flight refusal
    (undeclared probe, foreign artifact, ...). Nothing was started, so the
    turn leaves NO partial state — the refusal is loud through the raised
    error itself, and no partial-state row is written."""


class BaselineGateRed(CycleRunnerError):
    """B6-2: the per-cycle baseline regression gate is RED (or crashed —
    a crashed gate is never green). The cycle is BLOCKED: per-cell verdict
    rows are already on the ledger; no downstream cycle step executes."""


class LedgerLockUnavailable(CycleRunnerError):
    """The append lock could not be acquired (card f5a3f80d).

    Appends NEVER degrade to an unlocked write: a missing lock primitive
    or a failed flock is a loud failure, never a silent-loss window.
    """


@contextlib.contextmanager
def ledger_append_lock(path: Path):
    """Exclusive per-ledger lock spanning read -> rewrite -> sidecar.

    Card f5a3f80d: ``append_row`` is a read-append-atomic-rewrite; two
    concurrent writers could both read the same bytes and silently lose
    the loser's row. The lock lives on a ``<ledger>.lock`` sidecar file
    (fd-backed ``flock``, auto-released on crash) and covers ONLY the
    short append section — never the whole ``run_cycle``. Any lock failure
    raises :class:`LedgerLockUnavailable` (fail loud).
    """
    if fcntl is None:
        raise LedgerLockUnavailable(
            "append lock primitive (fcntl) unavailable on this platform; "
            "refusing unlocked ledger append")
    path = Path(path)
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as exc:
            raise LedgerLockUnavailable(
                f"append lock acquisition failed for {lock_path}: {exc}")
        try:
            yield lock_path
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _iso(now: datetime | None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _repo_rel(path: Path) -> str:
    """Repo-relative string when the path lives under REPO_ROOT (env-free
    refs; byte-identical bodies across checkouts), absolute otherwise."""
    resolved = Path(path).resolve()
    try:
        return str(resolved.relative_to(REPO_ROOT))
    except ValueError:
        return str(resolved)


def _git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT,  # noqa: S607 —
            # git is on PATH by repo tooling contract (replay.py:81); fixed
            # argv, no shell.
            capture_output=True, text=True, timeout=10).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


# ---------------------------------------------------------------------------
# cycle ledger: durable monotonically-increasing cycle numbering
# ---------------------------------------------------------------------------
def read_ledger(path: Path) -> list[dict[str, Any]]:
    """Read cycle-ledger rows; loud on foreign schema (never guess)."""
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("schema") != CYCLE_LEDGER_SCHEMA:
            raise CycleRunnerError(
                f"cycle ledger at {path} carries foreign row schema "
                f"{rec.get('schema')!r} — refusing")
        rows.append(rec)
    return rows


def cycle_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only executed-cycle rows (typed markers carry no cycle_number)."""
    return [r for r in rows if r.get("kind") == KIND_CYCLE]


def chain_prior_hash(rows: list[dict[str, Any]]) -> str | None:
    """The anchor hash the next cycle-open is gated against: the hash
    recorded by the LATEST row among kinds ``cycle`` and
    ``anchor-rechained``, by ledger position (card ca88b010). Blocked
    markers, gate-verdict rows, and emission rows never contribute; the
    amendment-1 gate itself is unchanged — it still refuses any manifest
    whose on-disk hash differs from this value."""
    for row in reversed(rows):
        kind = row.get("kind")
        if kind == KIND_CYCLE:
            found = (row.get("anchor") or {}).get("manifest_sha256")
        elif kind == KIND_RECHAIN:
            found = row.get("to_hash")
        else:
            continue
        if found:
            return str(found)
    return None


def next_cycle_number(rows: list[dict[str, Any]]) -> int:
    """The next cycle ordinal: max(existing)+1, 1 on an empty ledger.

    A duplicate cycle_number in the ledger means the append-only file was
    overwritten — refuse loudly (durable numbering is the contract; AC1)."""
    nums = [int(r["cycle_number"]) for r in cycle_rows(rows)]
    if len(set(nums)) != len(nums):
        raise CycleRunnerError(
            f"cycle ledger carries duplicate cycle_number(s) {sorted(nums)} — "
            "the append-only ledger must never be overwritten (AC1)")
    return (max(nums) + 1) if nums else 1


def canonical_row_body(row: dict[str, Any]) -> dict[str, Any]:
    """The row minus its derived id + wall-clock header fields."""
    return {k: v for k, v in row.items()
            if k not in ROW_CLOCK_FIELDS}


def row_id(body: dict[str, Any]) -> str:
    blob = json.dumps(body, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def append_row(path: Path, row: dict[str, Any], *,
               _locked: bool = False) -> str:
    """Append ONE row (locked read + atomic rewrite + checksum sidecar).

    Card f5a3f80d: the whole read-append-rewrite section — including the
    checksum sidecar write — holds the exclusive per-ledger lock so two
    concurrent writers serialize instead of silently losing a row.

    ``_locked=True`` (card ca88b010): the caller ALREADY holds
    :func:`ledger_append_lock`. This is the chain hand-off's re-entry
    path — its conditions must be re-read and re-evaluated inside the
    same exclusive lock that covers the append (check-then-act closed),
    and re-acquiring flock on a second fd under the held lock would
    deadlock. It is never an unlocked write: without the held lock the
    default path locks exactly as before.
    """
    path = Path(path)
    guard = (contextlib.nullcontext() if _locked
             else ledger_append_lock(path))
    with guard:
        existing = path.read_bytes() if path.exists() else b""
        if existing and not existing.endswith(b"\n"):
            existing += b"\n"
        line = (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
        A.write_atomic(path, existing + line)
        return A.write_checksum_sidecar(path)


def build_cycle_row(*, cycle_number: int, cycle_id: str, run_id: str,
                    code_commit: str, probe_what: str, probe_why: str,
                    mining_summary: dict[str, Any],
                    conversion_summary: dict[str, Any],
                    meta_records_count: int, scorecard: dict[str, Any],
                    scorecard_sha256: str, scorecard_path: Path,
                    anchor: dict[str, Any] | None = None,
                    feed_quality: dict[str, Any] | None = None,
                    now: datetime | None = None) -> dict[str, Any]:
    """One executed-cycle ledger row (env-free body; clock in headers)."""
    row: dict[str, Any] = {
        "schema": CYCLE_LEDGER_SCHEMA,
        "kind": KIND_CYCLE,
        "cycle_number": int(cycle_number),
        "cycle_id": cycle_id,
        "run_id": run_id,
        "code_commit": code_commit,
        "anchor": anchor,
        "feed_quality": feed_quality,
        "divergent_probe": {"what": probe_what, "why": probe_why},
        "mining": {
            "batch_id": mining_summary.get("batch_id"),
            "profile_ref": mining_summary.get("profile_ref"),
            "splits_enumerated": mining_summary.get("splits_enumerated"),
            "calibration_passing": mining_summary.get("calibration_passing"),
            "quarantined": mining_summary.get("quarantined"),
        },
        "conversions": {
            "attempts": conversion_summary.get("attempts"),
            "converted": conversion_summary.get("converted"),
            "not_converted": conversion_summary.get("not_converted"),
            "inert": conversion_summary.get("inert"),
            "halted": conversion_summary.get("halted"),
            "mortality": conversion_summary.get("mortality"),
            "cycle_blocked": conversion_summary.get("cycle_blocked"),
            "halt_reason": conversion_summary.get("halt_reason"),
            "evaluation_reads": conversion_summary.get("evaluation_reads"),
        },
        "meta_test": {"records": int(meta_records_count)},
        "scorecard": {
            "id": scorecard.get("scorecard_id"),
            "ref": scorecard.get("scorecard_ref"),
            "sha256": scorecard_sha256,
            "path": _repo_rel(scorecard_path),
        },
        "completed_at_utc": _iso(now),
    }
    row["row_id"] = row_id(canonical_row_body(row))
    return row


def build_gate_verdict_row(cell: dict[str, Any], report: dict[str, Any],
                           *, now: datetime | None = None) -> dict[str, Any]:
    """One per-cell baseline-gate verdict row (B6-2, append-only): typed
    marker carrying the 0-tolerance verdict + the flag provenance; env-free
    canonical body, wall clock only in the header field."""
    red = report.get("verdict") != "GREEN" or not cell.get("match_all")
    row: dict[str, Any] = {
        "schema": CYCLE_LEDGER_SCHEMA,
        "gate_schema": report.get("schema"),
        "kind": KIND_GATE,
        "cell_id": cell["cell_id"],
        "cell_verdict": cell["verdict"],
        "gate_verdict": report.get("verdict"),
        "recorded": cell.get("recorded"),
        "replayed": cell.get("replayed"),
        "match": cell.get("match"),
        "deltas": cell.get("deltas"),
        # card 13068b42 AC1: the tiered compare's audit fields — the
        # dispatch tier ("hash-clean"/"declared-growth", absent on the
        # 0-tolerance IS cells), the named check outcomes, and the
        # trade-set hash evidence (append-only prefix proof).
        "tier": cell.get("tier"),
        "checks": cell.get("checks"),
        "trade_set": cell.get("trade_set"),
        "container_lineage": report.get("container_lineage"),
        "feed_quality_flag": report.get("feed_quality_flag"),
        "defect_card_instruction": (report.get("defect_card_instruction")
                                    if red else None),
        "cycle_number": None,
        "completed_at_utc": _iso(now),
    }
    row["row_id"] = row_id(canonical_row_body(row))
    return row


def _resolve_live_db() -> str | None:
    """Market-DB resolution for the per-cycle gate (card 36dfebd0).

    AYUMI_MARKET_DB wins; otherwise the repo-local live DuckDB is used
    when present. Returns None (stageb then raises its own loud
    SnapshotError, now durably recorded) rather than silently falling
    back to the stageb's stale placeholder path."""
    env_db = os.environ.get("AYUMI_MARKET_DB")
    if env_db:
        return env_db
    repo_db = REPO_ROOT / "data/ayumi_market.duckdb"
    return str(repo_db) if repo_db.exists() else None


def _persist_gate_crash(out_dir: Path, run_id: str, exc: Exception) -> None:
    """Durably record WHY the baseline gate crashed (card 36dfebd0 AC).

    Writes <out_dir>/baseline-gate/<run_id>/gate-crash.json with the
    exception type, message and full traceback. Best-effort: a crash
    must still surface through the RED verdict + ledger marker even if
    this write itself fails."""
    try:
        crash_dir = Path(out_dir) / "baseline-gate" / run_id
        crash_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "ayumi-rsi-v2-gate-crash-v1",
            "run_id": run_id,
            "exception_type": type(exc).__name__,
            "message": str(exc),
            "traceback": traceback.format_exception(exc),
        }
        (crash_dir / "gate-crash.json").write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001 — durability is best-effort
        pass


def execute_baseline_gate(*, baseline_gate_fn: Callable[[], dict[str, Any]]
                          | None, cycle_ledger_path: Path, out_dir: Path,
                          run_id: str,
                          prior_feed_quality: dict[str, Any] | None,
                          now: datetime | None) -> dict[str, Any]:
    """Run the per-cycle baseline regression gate and APPEND the per-cell
    verdict rows to the cycle ledger (never overwrite). A crashed gate is
    converted into a loud RED report (never green). Returns the gate
    report; the caller raises BaselineGateRed when it is not GREEN."""
    try:
        if baseline_gate_fn is None:
            # Production path: the deterministic B1 replay machinery over
            # the 8 recorded anchor cells (lazy import: heavy replay deps).
            # Live-DB resolution (card 36dfebd0): the stageb runner's
            # LIVE_DB_DEFAULT was a hardcoded placeholder path that
            # only AYUMI_MARKET_DB overrides — cycles launched without
            # that env crashed the gate with SnapshotError BEFORE any
            # artifact was written (16 ledger rows, 2026-12-01..05). The
            # runner now resolves the repo-local live DB itself so the
            # gate no longer depends on the launcher's env plumbing.
            from rsi_v2 import anchor_regression as AR
            report = AR.run_per_cycle(
                Path(out_dir) / "baseline-gate" / run_id,
                live_db=_resolve_live_db())
        else:
            report = baseline_gate_fn()
        if not isinstance(report, dict) or "verdict" not in report:
            raise CycleRunnerError(
                "baseline gate returned a non-report payload — treating as "
                "RED (a crashed gate is never green)")
        crash_reason = None
    except Exception as exc:  # noqa: BLE001 — crash ⇒ RED, never green
        _persist_gate_crash(Path(out_dir), run_id, exc)
        crash_reason = f"{type(exc).__name__}: {exc}"
        report = {
            "schema": "ayumi-rsi-v2-baseline-gate-verdict-v2",
            "verdict": "RED",
            "crashed": True,
            "error": f"{type(exc).__name__}: {exc}",
            "cells": [],
            "container_lineage": {"digest": None, "ok": False,
                                  "note": "gate crashed before lineage read"},
            "feed_quality_flag": {"status": prior_feed_quality.get("status")
                                  if prior_feed_quality else None,
                                  "flagged": False,
                                  "source": "prior cycle feed_quality"},
            "defect_card_instruction": (
                "BASELINE GATE CRASHED (never green): file a defect card; "
                "STOP and surface to Ava — never re-pin anchors."),
        }
    # flag consumption (B6-1 provenance → B6-2 gate): the prior executed
    # cycle's feed_quality block is the ledger-side provenance for this
    # comparison — the runner consumes it and OVERRIDES the report flag,
    # so a degraded/unverified prior cycle can never be silently green.
    if prior_feed_quality is not None:
        status = prior_feed_quality.get("status")
        report["feed_quality_flag"] = {
            "status": status, "flagged": status in ("degraded", "unverified"),
            "source": "prior cycle feed_quality provenance",
            "note": ("degraded/unverified feed provenance flagged on the "
                     "anchor comparison inputs — surfaced, never silently "
                     "compared" if status in ("degraded", "unverified")
                     else "prior cycle feed-quality provenance ok")}
    cells = report.get("cells") or []
    for cell in cells:
        append_row(Path(cycle_ledger_path),
                   build_gate_verdict_row(cell, report, now=now))
    if report.get("verdict") != "GREEN":
        # fail-loud and total: explicit blocked marker on the ledger too
        append_row(Path(cycle_ledger_path), build_marker_row(
            kind=KIND_BLOCKED,
            reason=("baseline regression gate RED: "
                    + ", ".join(sorted(c["cell_id"] for c in cells
                                       if not c.get("match_all")))
                    + (" (gate crashed: " + crash_reason[:300] + ")"
                       if report.get("crashed") else "")),
            manifest_ref=_repo_rel(Path(out_dir)),
            manifest_sha256=None, now=now))
    return report


def build_marker_row(*, kind: str, reason: str,
                     cycle_number: int | None = None,
                     cycle_3: bool = False, manifest_ref: str | None = None,
                     manifest_sha256: str | None = None,
                     now: datetime | None = None) -> dict[str, Any]:
    """Typed marker row (blocked cycle-open / missing emission): loud, on
    the ledger, consumes NO cycle ordinal."""
    row: dict[str, Any] = {
        "schema": CYCLE_LEDGER_SCHEMA,
        "kind": kind,
        "reason": reason,
        "cycle_number": cycle_number,
        "cycle_3": bool(cycle_3),
        "manifest_ref": manifest_ref,
        "manifest_sha256": manifest_sha256,
        "completed_at_utc": _iso(now),
    }
    row["row_id"] = row_id(canonical_row_body(row))
    return row


# ---------------------------------------------------------------------------
# meta_test_records feed (B5-2 records source = this runner)
# ---------------------------------------------------------------------------
def meta_test_records_from_ledger(rows: list[dict[str, Any]],
                                  *, cycle_id: str | None = None
                                  ) -> list[dict[str, Any]]:
    """Map this cycle's B3 conversion-ledger rows to RSI2-9 meta-test
    records (see module docstring for the verdict mapping). Unknown
    verdicts fail loud; one row per hypothesis per cycle (duplicates would
    corrupt the arms — metatest raises, and that is correct)."""
    records: list[dict[str, Any]] = []
    for r in rows:
        if cycle_id is not None and r.get("cycle_id") != cycle_id:
            continue
        verdict = r.get("verdict")
        if verdict == "CONVERTED":
            tested, survived = True, True
        elif verdict == "NOT-CONVERTED":
            tested, survived = True, False
        elif verdict in ("INERT", "HALT"):
            tested, survived = False, None
        else:
            raise CycleRunnerError(
                f"conversion ledger row {r.get('ledger_row_id')!r} carries "
                f"unknown verdict {verdict!r} — refusing to invent a "
                "meta-test outcome")
        records.append({
            "hypothesis_id": r["hypothesis_id"],
            "source_class": r["source_class"],
            "tested": tested,
            "survived": survived,
        })
    return records


# ---------------------------------------------------------------------------
# steps
# ---------------------------------------------------------------------------
def run_mining(*, tft_dir: Path, out_dir: Path, registry_path: Path,
               code_commit: str, seed: int = 20261124,
               n_permutations: int = 10_000,
               mine_fn: Callable[[list[str]], int] | None = None
               ) -> dict[str, Any]:
    """MINE step (B2): pipeline the TFT through mine.py; returns its JSON
    summary (+ ``profile_ref`` repo-relative). The zero-pass (homogeneous
    corpse) outcome is VALID and recorded, not an error."""
    mining_out_dir = Path(out_dir) / "mining"
    argv = ["--tft-dir", str(tft_dir), "--out-dir", str(mining_out_dir),
            "--seed", str(seed), "--n-permutations", str(n_permutations),
            "--registry", str(registry_path), "--code-commit", code_commit]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = (mine_fn or mine.main)(argv)
    if rc != 0:
        raise CycleRunnerError(f"B2 mining step failed rc={rc} "
                               f"(tft_dir={tft_dir})")
    try:
        summary = json.loads(buf.getvalue().strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise CycleRunnerError(
            f"B2 mining step did not emit a parseable JSON summary "
            f"({exc!r}) — refusing to guess") from exc
    if summary.get("profile"):
        summary["profile_ref"] = _repo_rel(Path(summary["profile"]))
    return summary


def _verify_digest(path: Path) -> None:
    """Digest-vs-sidecar integrity check for line-delimited artifacts
    (JSONL ledgers are not single-JSON parseable — the bytes checksum is
    the integrity contract, per conversion_ledger.append_row)."""
    recorded = Path(str(path) + ".sha256").read_text(encoding="utf-8").split()[0]
    actual = A.sha256_file(path)
    if recorded != actual:
        raise A.CorruptionError(
            f"sidecar checksum mismatch for {path.name}: "
            f"sidecar={recorded} actual={actual}")


def interior_feed_quality(*, tft_dir: Path,
                          conversion_ledger_path: Path,
                          feed_observation: dict[str, Any] | None = None,
                          rel_base: Path | None = None,
                          ) -> dict[str, Any]:
    """Cycle-interior feed-quality provenance (round-2 amendment 2):
    cycle-CLOSE integrity check over the artifacts this cycle consumed —
    checksum sidecars verified where present; an unverifiable input is
    REPORTED (status ``unverified``) and degrades the block, so the RSI2-9
    kill-line NEVER computes on unflagged data. Boundary freshness is the
    cycle-open anchor gate's job; this guard covers the interior. An
    operator-supplied ``feed_observation`` (e.g. watcher output) is carried
    verbatim when provided. Deterministic given the same inputs."""
    checks: list[dict[str, Any]] = []

    def _ref(p: Path) -> str:
        # NFR-1 (convert.py rel() convention): artifact refs are relative to
        # the cycle workspace when it lives under rel_base — body stays
        # env-free and byte-identical across locations.
        if rel_base is not None:
            try:
                return str(Path(p).resolve().relative_to(
                    Path(rel_base).resolve()))
            except ValueError:
                pass
        return _repo_rel(p)

    for label, path, schema in (
            ("tft_header", Path(tft_dir) / C.TFT_HEADER_NAME, C.HEADER_SCHEMA),
            ("conversion_ledger", Path(conversion_ledger_path),
             CL.ROW_SCHEMA)):
        ref = _ref(path)
        if not path.exists():
            checks.append({"check": label, "artifact": ref,
                           "status": "absent-input",
                           "reason": "not produced by this cycle's inputs"})
            continue
        sidecar = Path(str(path) + ".sha256")
        if not sidecar.exists():
            checks.append({"check": label, "artifact": ref,
                           "status": "unverified",
                           "reason": "no checksum sidecar to verify against"})
            continue
        try:
            if path.suffix == ".jsonl":
                _verify_digest(path)
            else:
                A.verify_json_artifact(path, expected_schema=schema)
            checks.append({"check": label, "artifact": ref,
                           "status": "verified"})
        except A.CorruptionError as exc:
            checks.append({"check": label, "artifact": ref,
                           "status": "degraded",
                           "reason": str(exc)})
    degraded = any(c["status"] in ("degraded", "unverified")
                   for c in checks)
    block: dict[str, Any] = {
        "status": "degraded" if degraded else "ok",
        "mode": "cycle-close-integrity",
        "checks": checks,
        "kill_line_note": ("RSI2-9 kill-line inputs flag: this block travels "
                           "with every cycle ledger row + scorecard — "
                           "degraded/unverified data is never unflagged"),
    }
    if feed_observation is not None:
        block["feed_observation"] = feed_observation
    return block


def compose_scorecard(*, cycle_id: str, run_id: str, code_commit: str,
                      ledger_path: Path, findings_store_path: Path,
                      v1_path: Path, tft_dir: Path,
                      cells_report: dict[str, Any] | None,
                      run_summary: dict[str, Any],
                      meta_test_records: list[dict[str, Any]] | None,
                      cycle_number: int, now: datetime | None,
                      feed_quality: dict[str, Any] | None = None,
                      ) -> dict[str, Any]:
    """Build the cycle scorecard through the LANDED B5 pure builders with
    the runner's real ``meta_test_records`` + explicit cycle ordinal
    (production cycle ids are date-shaped; ``metatest.parse_cycle_number``
    is explicitly NOT a reliable ordinal — the runner supplies its durable
    one). Absent inputs become explicit insufficient blocks (B5 contract);
    corrupt/foreign inputs raise (fail-loud)."""
    ledger_rows = (CL.read_rows(Path(ledger_path))
                   if Path(ledger_path).exists() else None)
    findings_records = (ledger_v2.read_ledger(Path(findings_store_path))
                        if Path(findings_store_path).exists() else None)
    tft_header = None
    tft_rows = None
    if Path(tft_dir).exists() and (Path(tft_dir) / C.TFT_HEADER_NAME).exists():
        tft_header = C.open_tft(Path(tft_dir))
        # per-trade rows for the report-only ambiguity band (card 93b3ef3a,
        # rework r1): the runner's card OVERWRITES the convert hook's
        # provisional one, so it must carry the rows too or the published
        # scorecard loses the band. Contract-invalid tables raise here
        # (fail-loud), per the stated contract of this function.
        tft_rows = list(C.iter_rows(Path(tft_dir)))
    cov_path = SC.default_coverage_manifest_path()
    hypotheses = run_summary.get("hypotheses")
    card = SC.build_scorecard(
        cycle_id=cycle_id, run_id=run_id, code_commit=code_commit,
        ledger_rows=ledger_rows,
        coverage_summary=SC.load_coverage_summary(cov_path),
        coverage_manifest_ref=_repo_rel(cov_path),
        findings_records=findings_records,
        cells_report=cells_report, tft_header=tft_header, tft_rows=tft_rows,
        evaluation_reads=run_summary.get("evaluation_reads"),
        hypotheses_processed=(len(hypotheses)
                              if isinstance(hypotheses, list) else None),
        meta_test_records=meta_test_records,
        meta_test_cycle_number=cycle_number,
        now=now)
    if feed_quality is not None:
        # RSI2-9 interior guard (round-2 amendment 2): the published
        # scorecard CARRIES the feed-quality provenance block. scorecard.py
        # is NOT modified — the block is added through the landed pure
        # builders BEFORE the identity computation, so scorecard_id remains
        # verifiable with the landed scorer (it hashes the whole body).
        card["feed_quality"] = feed_quality
        card["scorecard_id"] = SC.scorecard_id(card)
        card["scorecard_ref"] = f"scorecard-{card['scorecard_id'][:12]}"
    return card


def load_cells_report(path: Path | None) -> dict[str, Any] | None:
    """Optional per-cycle factory cell-floor report
    ({cells_tested, qualifiers[, source]}); validated by the landed
    ``_cells_block`` at build time (invalid reports fail loud)."""
    if path is None:
        return None
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise CycleRunnerError(
            f"cells report at {path} is not a JSON object — refusing")
    return payload


def load_feed_observation(path: Path | None) -> dict[str, Any] | None:
    """Optional operator-supplied interior feed observation (e.g. watcher
    output), carried VERBATIM on the cycle's feed_quality block."""
    if path is None:
        return None
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise CycleRunnerError(
            f"feed observation at {path} is not a JSON object — refusing")
    return payload


# ---------------------------------------------------------------------------
# the runner
# ---------------------------------------------------------------------------
def _attempt_guarded(fn: Callable[..., dict[str, Any]]):
    """Guarantee a durable attempt record for EVERY cycle turn (card
    509c9259, DELEG-REF).

    A dispatcher turn that dies mid-run (SIGKILL, host exec abort, gateway
    restart) cannot report its own death: no handler runs. The guarantee is
    therefore STRUCTURAL — the attempt record is written BEFORE the first
    step of the cycle, so a hard kill leaves a durable, explicit
    ``in_progress`` record naming the phase the turn reached. On top of
    that, any exception the runner DOES catch is recorded as a loud
    ``cycle-partial-state`` marker on the cycle ledger (no cycle ordinal
    consumed, so the durable numbering never gains a hole).

    Terminal states:
    * success → ``complete`` (the ledger cycle row IS the complete record),
    * anchor-gate / baseline-gate refusal → ``blocked`` (those paths
      already append their own loud ``cycle-open-blocked`` marker),
    * anything else → ``failed`` + the loud partial-state marker.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        bound = inspect.signature(fn).bind_partial(*args, **kwargs)
        bound.apply_defaults()
        given = bound.arguments
        cycle_id = str(given.get("cycle_id") or "")
        ledger_path = Path(given.get("cycle_ledger_path")
                           or DEFAULT_CYCLE_LEDGER)
        now = given.get("now")
        attempt = CA.Attempt.open(
            cycle_ledger_path=ledger_path, cycle_id=cycle_id,
            code_commit=given.get("code_commit"), now=now)
        given["attempt"] = attempt
        try:
            result = fn(*bound.args, **bound.kwargs)
        except CycleRefused as exc:
            # A pre-flight refusal: NOTHING was started, so there is no
            # partial state to record — the raised error is the loud
            # signal. No partial-state row is written.
            attempt.block(exc, now=now,
                          reason="pre-flight refusal (no cycle work started)")
            raise
        except AS.AnchorGateBlocked as exc:
            attempt.block(exc, now=now,
                          reason="cycle-open anchor gate refused (fail-closed)")
            raise
        except BaselineGateRed as exc:
            attempt.block(exc, now=now,
                          reason="baseline regression gate RED (cycle blocked)")
            raise
        except Exception as exc:  # noqa: BLE001 — the turn died with
            # partial state; it MUST be recorded loudly, then re-raised.
            attempt.fail(exc, cycle_ledger_path=ledger_path, now=now)
            raise
        attempt.complete(result, now=now)
        return result

    return wrapper


def guard_scorecard_emission(scorecard_path: Path, cycle_number: int,
                             cycle_ledger_path: Path,
                             now: datetime | None = None) -> None:
    """Every-cycle emission guard (Rin r1 INFO-3): a cycle that completes
    without a verifiable scorecard emission is a LOUD failure — stderr log
    line + ledger marker row (explicit failure state) + raised error. Cycle
    3 additionally cites the verdict-window semantics; cycle 3 can never be
    skipped silently."""
    try:
        A.verify_json_artifact(Path(scorecard_path),
                               expected_schema=SC.SCORECARD_SCHEMA)
        return
    except A.CorruptionError as exc:
        reason = (f"cycle {cycle_number} completed without a verifiable "
                  f"scorecard emission: {exc}")
        if cycle_number == MT.N_TARGET:
            reason += (" — Rin r1 INFO-3: the verdict window is strictly "
                       "cycle 3; a skipped cycle-3 emission lands concluded "
                       "with no flag and the recorded verdict remains on the "
                       "(never-emitted) cycle-3 scorecard. This skip is "
                       "RECORDED LOUDLY and the cycle FAILS.")
        marker = build_marker_row(
            kind=KIND_EMISSION_MISSING, reason=reason,
            cycle_number=cycle_number,
            cycle_3=(cycle_number == MT.N_TARGET), now=now)
        append_row(Path(cycle_ledger_path), marker)
        print(f"[cycle-runner] LOUD: {reason}", file=sys.stderr)
        raise CycleRunnerError(reason) from exc


@_attempt_guarded
def run_cycle(*, cycle_id: str, tft_dir: Path, backlog_dir: Path,
              out_dir: Path, probe_what: str, probe_why: str,
              cycle_ledger_path: Path = DEFAULT_CYCLE_LEDGER,
              registry_path: Path = DEFAULT_REGISTRY,
              conversions_dir: Path = DEFAULT_CONVERSIONS_DIR,
              findings_store_path: Path = DEFAULT_FINDINGS_STORE,
              v1_path: Path = DEFAULT_V1_FINDINGS,
              anchor_manifest_path: Path = DEFAULT_ANCHOR_MANIFEST,
              baseline_gate_fn: Callable[[], dict[str, Any]] | None = None,
              baseline_gate_enabled: bool = False,
              feed_observation_path: Path | None = None,
              cells_report_path: Path | None = None,
              run_id: str | None = None, code_commit: str | None = None,
              now: datetime | None = None, seed: int = 20261124,
              n_permutations: int = 10_000,
              mine_fn: Callable[[list[str]], int] | None = None,
              convert_fn: Callable[..., dict[str, Any]] | None = None,
              gate_fn: Callable[..., tuple[dict[str, Any], str]] | None = None,
              attempt: CA.Attempt | None = None,
              ) -> dict[str, Any]:
    """Execute ONE v2 cycle: FAIL-CLOSED anchor gate → MINE (B2) →
    FILTER LAB (B3) → SCORECARD (B5) with the real records feed, durable
    numbering, and the cycle-3 emission guard. Returns the cycle result.

    ``mine_fn``/``convert_fn``/``gate_fn`` are injectable for deterministic
    tests (production: ``mine.main`` / ``convert.run_cycle`` /
    ``anchor_set.gate_cycle_open``). ``baseline_gate_fn`` (B6-2) returns a
    gate report; production default replays the 8 anchor cells through the
    B1 machinery (``anchor_regression.run_per_cycle``). The gate executes
    when ``baseline_gate_enabled`` is True (the production CLI always
    passes True) or an explicit ``baseline_gate_fn`` is injected — the
    heavy replay default never fires uninvited in plain API runs.
    """
    if not probe_what or not probe_why:
        raise CycleRefused(
            "anti-average directive: every cycle must declare a deliberately "
            "divergent probe (what + why) — refusing an undeclared cycle")
    started_at = _iso(now)
    rows = read_ledger(cycle_ledger_path)
    if attempt is not None:
        # The run dir is the cycle's artifact workspace. It is recorded
        # BEFORE the first write so that a turn that dies anywhere — the
        # baseline gate included — can have its leftovers INVENTORIED by
        # the partial-state row instead of being silently left behind.
        attempt.update(CA.PHASE_CYCLE_OPEN, now=now,
                       run_dir=str(Path(out_dir)))

    # -- cycle-open anchor gate (fail-closed; consumes NO ordinal) --------
    # Absence-fail-closed governs the chain's birth; hash-unchanged governs
    # its life (round-3 amendment 1): the prior hash is the one recorded by
    # the latest row among kinds cycle and anchor-rechained (card ca88b010
    # chain hand-off); an authorized supersession moves the chain via the
    # orchestrator-run rechain action, never by editing the ledger.
    prior_cycles = cycle_rows(rows)
    prior_hash = chain_prior_hash(rows)
    gate = gate_fn or AS.gate_cycle_open
    try:
        _manifest, anchor_sha = gate(Path(anchor_manifest_path), prior_hash)
    except AS.AnchorGateBlocked as exc:
        marker = build_marker_row(
            kind=KIND_BLOCKED, reason=str(exc),
            manifest_ref=_repo_rel(Path(anchor_manifest_path)),
            manifest_sha256=prior_hash, now=now)
        append_row(Path(cycle_ledger_path), marker)
        raise

    ordinal = next_cycle_number(rows)
    code_commit = code_commit or _git_commit()
    # Deterministic run id (wall-clock-free): paths and refs stay stable
    # for identical inputs.
    run_id = run_id or f"{cycle_id}-n{ordinal:03d}"
    if attempt is not None:
        # The attempt record names the ordinal/run the turn is working on.
        # The ordinal is NOT consumed until the final ledger row is
        # appended: it is recorded as ``intended_cycle_number`` so a dead
        # turn never looks like it consumed one.
        attempt.update(CA.PHASE_CYCLE_OPEN, now=now, run_id=run_id,
                       intended_cycle_number=ordinal,
                       code_commit=code_commit)

    # -- BASELINE REGRESSION GATE (B6-2, fail-loud; per-cell verdict rows
    #    appended; a crashed gate is never green; red BLOCKS the cycle
    #    before ANY downstream step) ---------------------------------------
    if baseline_gate_enabled or baseline_gate_fn is not None:
        if attempt is not None:
            attempt.update(CA.PHASE_BASELINE_GATE, now=now)
        prior_feed_quality = (prior_cycles[-1].get("feed_quality")
                              if prior_cycles else None)
        gate_report = execute_baseline_gate(
            baseline_gate_fn=baseline_gate_fn,
            cycle_ledger_path=Path(cycle_ledger_path), out_dir=out_dir,
            run_id=run_id, prior_feed_quality=prior_feed_quality, now=now)
        if gate_report["verdict"] != "GREEN":
            print(f"[cycle-runner] BASELINE GATE RED: cycle BLOCKED "
                  f"({gate_report.get('defect_card_instruction', '')})",
                  file=sys.stderr)
            raise BaselineGateRed(
                f"baseline regression gate RED — cycle BLOCKED "
                f"({len(gate_report.get('cells') or [])} verdict rows "
                "appended; no downstream cycle step executed)")

    out_dir = Path(out_dir)
    tft_dir = Path(tft_dir)
    ledger_path = Path(conversions_dir) / f"conversion-ledger-{cycle_id}.jsonl"
    anchor_row_field = {
        "manifest_ref": _repo_rel(Path(anchor_manifest_path)),
        "manifest_sha256": anchor_sha,
        "authority": _manifest.get("governance", {}).get("authority"),
    }

    # -- MINE (B2) ---------------------------------------------------------
    if attempt is not None:
        attempt.update(CA.PHASE_MINE, now=now)
    mining_summary = run_mining(
        tft_dir=tft_dir, out_dir=out_dir, registry_path=Path(registry_path),
        code_commit=code_commit, seed=seed, n_permutations=n_permutations,
        mine_fn=mine_fn)

    # -- FILTER LAB (B3, landed composition; per-cycle ledger) -------------
    if attempt is not None:
        attempt.update(CA.PHASE_FILTER_LAB, now=now)
    summary = (convert_fn or convert.run_cycle)(
        cycle_id=cycle_id, backlog_dir=Path(backlog_dir), tft_dir=tft_dir,
        registry_path=Path(registry_path), out_dir=out_dir,
        ledger_path=ledger_path,
        findings_store_path=Path(findings_store_path),
        v1_path=Path(v1_path), run_id=run_id, code_commit=code_commit,
        now=now)

    # -- SCORECARD (B5 via landed pure builders + real records) ------------
    if attempt is not None:
        attempt.update(CA.PHASE_SCORECARD, now=now)
    records = meta_test_records_from_ledger(
        CL.read_rows(ledger_path) if ledger_path.exists() else [],
        cycle_id=cycle_id)
    feed_quality = interior_feed_quality(
        tft_dir=tft_dir, conversion_ledger_path=ledger_path,
        feed_observation=load_feed_observation(
            Path(feed_observation_path) if feed_observation_path else None),
        rel_base=out_dir)
    card = compose_scorecard(
        cycle_id=cycle_id, run_id=run_id, code_commit=code_commit,
        ledger_path=ledger_path,
        findings_store_path=Path(findings_store_path), v1_path=Path(v1_path),
        tft_dir=tft_dir, cells_report=load_cells_report(cells_report_path),
        run_summary=summary, meta_test_records=records,
        cycle_number=ordinal, now=now, feed_quality=feed_quality)
    scorecard_path = out_dir / "runs" / run_id / "scorecard.json"
    scorecard_sha = SC.write_scorecard(card, scorecard_path)
    if attempt is not None:
        # The scorecard exists on disk BEFORE the cycle row is appended —
        # record its path so a turn that dies in between leaves a pointer
        # to the orphaned artifact (it is never deleted silently).
        attempt.update(CA.PHASE_SCORECARD, now=now,
                       scorecard_path=str(scorecard_path))

    # -- cycle emission guard (every cycle; cycle 3 NEVER silently) -------
    guard_scorecard_emission(scorecard_path, ordinal, cycle_ledger_path,
                             now=now)

    # -- durable ledger row (append-only, monotonic; no overwrites) --------
    if attempt is not None:
        attempt.update(CA.PHASE_COMMIT, now=now)
    row = build_cycle_row(
        cycle_number=ordinal, cycle_id=cycle_id, run_id=run_id,
        code_commit=code_commit, probe_what=probe_what, probe_why=probe_why,
        mining_summary=mining_summary, conversion_summary=summary,
        meta_records_count=len(records), scorecard=card,
        scorecard_sha256=scorecard_sha, scorecard_path=scorecard_path,
        anchor=anchor_row_field, feed_quality=feed_quality, now=now)
    append_row(Path(cycle_ledger_path), row)
    return {
        "cycle_number": ordinal,
        "cycle_id": cycle_id,
        "run_id": run_id,
        "ledger_row_id": row["row_id"],
        "ledger_row": row,
        "scorecard_path": str(scorecard_path),
        "mining": mining_summary,
        "conversion_summary": summary,
        "started_at_utc": started_at,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="RSI v2 B6-1 cycle runner (MINE -> FILTER LAB -> "
                    "SCORECARD; durable cycle numbering + real records feed)")
    ap.add_argument("--cycle-id", required=True,
                    help="production cycle id (date-shaped ok; the durable "
                         "ordinal comes from the ledger, not the id)")
    ap.add_argument("--tft-dir", required=True, help="tft_trade_v1 table dir")
    ap.add_argument("--backlog-dir", required=True,
                    help="backlog v2 store dir (registered hypotheses)")
    ap.add_argument("--out-dir", required=True, help="cycle workspace dir")
    ap.add_argument("--probe-what", required=True,
                    help="anti-average divergent probe: what was probed")
    ap.add_argument("--probe-why", required=True,
                    help="anti-average divergent probe: why (LLM-prior "
                         "deviation rationale)")
    ap.add_argument("--cells-report", default=None,
                    help="optional per-cycle cell-floor report JSON")
    ap.add_argument("--feed-observation", default=None,
                    help="optional interior feed observation JSON (watcher "
                         "output), carried verbatim on feed_quality")
    ap.add_argument("--cycle-ledger", default=str(DEFAULT_CYCLE_LEDGER))
    ap.add_argument("--anchor-manifest", default=str(DEFAULT_ANCHOR_MANIFEST),
                    help="v2-anchor-set manifest (cycle-open fails closed "
                         "without it)")
    ap.add_argument("--registry", default=str(DEFAULT_REGISTRY))
    ap.add_argument("--conversions-dir", default=str(DEFAULT_CONVERSIONS_DIR))
    ap.add_argument("--findings-store", default=str(DEFAULT_FINDINGS_STORE))
    ap.add_argument("--v1-findings", default=str(DEFAULT_V1_FINDINGS))
    ap.add_argument("--seed", type=int, default=20261124)
    ap.add_argument("--n-permutations", type=int, default=10_000)
    ap.add_argument("--code-commit", default=None)
    ap.add_argument("--now", default=None,
                    help="ISO UTC instant override (deterministic tests)")
    ap.add_argument("--no-audit-prior-slots", action="store_true",
                    help="skip the dispatcher-slot audit that runs BEFORE "
                         "the cycle (the audit marks any earlier slot whose "
                         "artifacts are missing; card 509c9259)")
    args = ap.parse_args(argv)
    now = (datetime.fromisoformat(args.now.replace("Z", "+00:00"))
           if args.now else None)
    # -- SLOT AUDIT (card 509c9259) -------------------------------------
    # Runs BEFORE the cycle: a dispatcher slot that died without leaving
    # ANY artifact (the turn never reached the runner, or died before its
    # first write) leaves no attempt record — only this audit can see it.
    # It is loud but NON-FATAL: the audit must never block a live cycle.
    if not args.no_audit_prior_slots:
        try:
            audit = CA.audit_recent_slots(
                cycle_ledger_path=Path(args.cycle_ledger),
                spot_check_dir=(Path(args.cycle_ledger).resolve().parent
                                / "spot-checks"),
                now=now)
            if audit.get("incomplete"):
                print(f"[cycle-runner] LOUD: dispatcher slots incomplete: "
                      f"{', '.join(audit['incomplete'])} "
                      f"(marked in the partial-state ledger; "
                      f"{audit.get('ledger_error') or 'no ledger error'})",
                      file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 — the audit is a monitor,
            # never a gate: it must not stop a cycle from running.
            print(f"[cycle-runner] LOUD: dispatcher-slot audit failed: "
                  f"{type(exc).__name__}: {exc} (the cycle still runs)",
                  file=sys.stderr)
    try:
        result = run_cycle(
            cycle_id=args.cycle_id, tft_dir=Path(args.tft_dir),
            backlog_dir=Path(args.backlog_dir), out_dir=Path(args.out_dir),
            probe_what=args.probe_what, probe_why=args.probe_why,
            cycle_ledger_path=Path(args.cycle_ledger),
            registry_path=Path(args.registry),
            conversions_dir=Path(args.conversions_dir),
            findings_store_path=Path(args.findings_store),
            v1_path=Path(args.v1_findings),
            anchor_manifest_path=Path(args.anchor_manifest),
            feed_observation_path=(Path(args.feed_observation)
                                   if args.feed_observation else None),
            cells_report_path=(Path(args.cells_report)
                               if args.cells_report else None),
            code_commit=args.code_commit, now=now, seed=args.seed,
            n_permutations=args.n_permutations,
            # B6-2: the production CLI ALWAYS runs the per-cycle baseline
            # regression gate (fail-loud; a crashed gate is never green).
            baseline_gate_enabled=True)
    except AS.AnchorGateBlocked as exc:
        print(f"[cycle-runner] BLOCKED: {exc}", file=sys.stderr)
        return 2
    except BaselineGateRed as exc:
        print(f"[cycle-runner] BLOCKED (baseline gate): {exc}", file=sys.stderr)
        return 3
    except CycleRunnerError as exc:
        print(f"[cycle-runner] FAIL: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({
        "cycle_number": result["cycle_number"],
        "run_id": result["run_id"],
        "ledger_row_id": result["ledger_row_id"],
        "scorecard_path": result["scorecard_path"],
        "mining_batch_id": result["mining"].get("batch_id"),
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
