"""B3 eligibility lock: the cycle-start population freeze (RSI2-7, design §6).

"…on an eligibility population LOCKED at cycle start" — the lock freezes the
paired comparison's BEFORE side: the evaluation-partition trades eligible for
a hypothesis's conversion test (its evaluation sources ∩ its population
family), digested per cell at lock time.

Q9 clarification (card 41ca0648 ORCHESTRATOR REVIEW): evaluation windows are
CLOSED at lock time — the stored window's upper bound IS the lock time.
Post-lock live arrivals are structurally outside the window (next cycle's
growth); a backdated arrival INSIDE a locked window is a lock violation →
HALT (frozen-evidence mutation).

Enforcement (attempt time): re-read the SAME rows through the contract,
recompute the per-cell digests + ``population_sha256``; re-verify the lock
artifact's own content hash; re-check ``evaluation_conflicts`` against the
current registry (registry growth). Any difference raises
``EligibilityLockError`` naming the hypothesis, the offending cell(s), the
expected vs observed digests and the phase — there is NO code path that
silently rebuilds a population and proceeds (§8: HALT class → quarantine +
cycle block + defect card).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rsi_v2 import artifacts as A
from rsi_v2 import contract as C
from rsi_v2 import partitions as P

LOCK_SCHEMA = "ayumi-eligibility-lock-v1"


class EligibilityLockError(RuntimeError):
    """Loud lock violation. ``phase`` names where:
    lock-creation | duplicate-lock | no-population | span-ref |
    lock-artifact | re-derive | registry-growth."""

    def __init__(self, message: str, *, phase: str,
                 hypothesis_id: str | None = None,
                 detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.phase = phase
        self.hypothesis_id = hypothesis_id
        self.detail = detail or {}


# ---------------------------------------------------------------------------
# floor anchor (imported, never re-implemented — replay.py precedent)
# ---------------------------------------------------------------------------
def compute_rr_floor_hash() -> str:
    """The Owner-owned R:R floor's version hash via ``stageb._rr_floor_anchor``.

    Deferred import: stageb pulls the heavy runner graph; the pure lock/eval
    paths accept an injected hash instead (tests), the CLI computes it here.
    """
    import rsi_cycle_runner_stageb as stageb  # scripts/ on sys.path (conftest)

    return stageb._rr_floor_anchor()["version_hash"]


def resolve_code_commit(repo_hint: Path | None = None) -> str:
    """The current git commit of the repo carrying scripts/rsi_v2."""
    import shutil
    import subprocess

    hint = Path(repo_hint) if repo_hint else Path(__file__).resolve().parents[1]
    git = shutil.which("git")
    if git is None:
        raise EligibilityLockError("git executable not found on PATH",
                                   phase="lock-creation")
    out = subprocess.run([git, "rev-parse", "HEAD"], cwd=hint,  # noqa: S603
                         capture_output=True, text=True, timeout=30)
    # S603 justification: fixed argv (git rev-parse HEAD), resolved via
    # shutil.which, no untrusted input reaches the command; precedent:
    # repo per-file S603/S607 targeted ignores (card 980a0289).
    if out.returncode != 0:
        raise EligibilityLockError(
            f"cannot resolve code_commit: {out.stderr.strip()}", phase="lock-creation")
    return out.stdout.strip()


# ---------------------------------------------------------------------------
# population derivation (evaluation sources ∩ population family)
# ---------------------------------------------------------------------------
def _parse_when(value: str) -> datetime:
    return P.parse_ts(value)


def clamped_windows(evaluation_sources: list[dict[str, Any]],
                    locked_at: datetime, *, hypothesis_id: str = None,
                    strict: bool = True) -> list[dict[str, Any]]:
    """Q9: windows close AT lock time — upper bound = locked_at. A window
    lying entirely after the lock can never hold locked trades → refusal."""
    out = []
    for src in evaluation_sources:
        start, end = _parse_when(src["window"][0]), _parse_when(src["window"][1])
        if end < start:
            raise EligibilityLockError(
                f"evaluation window inverted: {src['window']}", phase="lock-creation",
                hypothesis_id=hypothesis_id)
        clamped_end = min(end, locked_at)
        if clamped_end < start:
            if strict:
                raise EligibilityLockError(
                    f"evaluation window {src['window']} lies entirely after the "
                    f"lock time {locked_at.isoformat()} — it can never hold "
                    "locked trades", phase="no-population",
                    hypothesis_id=hypothesis_id)
            continue
        out.append({**src, "window": [src["window"][0], clamped_end.isoformat()]})
    return out


def _row_in_window(row: dict[str, Any], window: list[str]) -> bool:
    entry = _parse_when(row["entry_ts"])
    return _parse_when(window[0]) <= entry <= _parse_when(window[1])


def _matches_source(row: dict[str, Any], src: dict[str, Any]) -> bool:
    cells = src.get("cells") or []
    if cells and row["cell_id"] not in cells:
        return False
    return _row_in_window(row, src["window"])


def _family_matches(row: dict[str, Any], population: dict[str, Any]) -> bool:
    mode = population.get("cohort_mode", "family-pool")
    family = population.get("family")
    if mode == "cell":
        return True  # membership IS the evaluation source's cell list
    return P.cohort_key(row, mode) == family


def population_rows(rows: list[dict[str, Any]],
                    evaluation_sources: list[dict[str, Any]],
                    population: dict[str, Any]) -> list[dict[str, Any]]:
    """The eligibility population: rows inside any clamped evaluation window,
    from admissible source cells, in the hypothesis's population family.
    A row matching several sources is attributed to the FIRST (sorted order
    is the caller's; attribution only affects the per-source counters)."""
    out = []
    for row in rows:
        if not _family_matches(row, population):
            continue
        for src in evaluation_sources:
            if _matches_source(row, src):
                out.append(row)
                break
    return out


# ---------------------------------------------------------------------------
# digests (identity AND outcome — a mutated outcome breaks the lock)
# ---------------------------------------------------------------------------
def _cell_digest(cell_rows: list[dict[str, Any]]) -> dict[str, Any]:
    ids = sorted(r["trade_id"] for r in cell_rows)
    outcomes = sorted((r["trade_id"], r["outcome_r"], r["exit_ts"])
                      for r in cell_rows)
    return {
        "n": len(cell_rows),
        "trade_ids_sha256": hashlib.sha256(
            json.dumps(ids, sort_keys=True).encode("utf-8")).hexdigest(),
        "outcomes_sha256": hashlib.sha256(
            json.dumps(outcomes, sort_keys=True).encode("utf-8")).hexdigest(),
    }


def build_members(rows: list[dict[str, Any]]) -> dict[str, Any]:
    members: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        members.setdefault(row["cell_id"], []).append(row)
    return {cell: _cell_digest(members[cell]) for cell in sorted(members)}


def _population_sha(members: dict[str, Any], population: dict[str, Any],
                    evaluation_sources: list[dict[str, Any]]) -> str:
    body = json.dumps({"members": members, "population": population,
                       "evaluation_sources": evaluation_sources},
                      sort_keys=True).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


# ---------------------------------------------------------------------------
# lock creation (cycle start; append-only)
# ---------------------------------------------------------------------------
def create_lock(*, tft_dir: Path, hypothesis: dict[str, Any],
                registry_path: Path, out_dir: Path, cycle_id: str,
                code_commit: str, rr_floor_hash: str | None = None,
                now: datetime | None = None) -> tuple[dict[str, Any], Path]:
    """Create ONE ``ayumi-eligibility-lock-v1`` artifact for the hypothesis.

    Order (§6 + §5): duplicate check → span-ref resolution → Q3 source
    classes → registry-disjointness (registered windows) → population
    enumeration on Q9-closed windows → digests → atomic write + sidecar.
    """
    hypothesis_id = hypothesis["hypothesis_id"]
    payload = hypothesis["payload"]
    parts = payload["partitions"]
    population = dict(payload["tuple"].get("population") or {})
    population.setdefault("cohort_mode", "family-pool")
    evaluation = list(parts.get("evaluation") or [])
    span_refs = list(parts.get("discovery", {}).get("span_refs") or [])

    lock_dir = Path(out_dir) / "locks" / cycle_id
    lock_path = lock_dir / f"{hypothesis_id}.json"
    if lock_path.exists():
        raise EligibilityLockError(
            f"lock already exists for (cycle {cycle_id!r}, hypothesis "
            f"{hypothesis_id!r}) — re-locking is re-baselining; restart under "
            "a new cycle_id or fix forward (§6 append-only)",
            phase="duplicate-lock", hypothesis_id=hypothesis_id)

    # discovery span_refs must resolve (§5: unresolved → lock refusal)
    registry = P.load_registry(Path(registry_path))
    by_cohort = {rec["cohort"]: rec for rec in registry.get("records", [])}
    for ref in span_refs:
        if ref not in by_cohort:
            raise EligibilityLockError(
                f"discovery span_ref {ref!r} does not resolve to a registry "
                "record", phase="span-ref", hypothesis_id=hypothesis_id)

    for src in evaluation:
        P.check_evaluation_source(src.get("source_class", ""))
        conflicts = P.evaluation_conflicts(registry, (src["window"][0], src["window"][1]))
        if conflicts:
            named = "; ".join(f"{c['cohort']}/{c['cell'] or 'cohort-span'} "
                              f"[{c['start']} .. {c['end']}] (batch {c['batch_id']})"
                              for c in conflicts)
            raise EligibilityLockError(
                f"evaluation window {src['window']} intersects recorded "
                f"discovery span(s): {named} — evaluation data must never "
                "overlap prior mining/selection (RSI2-14)",
                phase="lock-creation", hypothesis_id=hypothesis_id,
                detail={"overlapping_spans": conflicts})

    locked_at = now or datetime.now(timezone.utc)
    sources = clamped_windows(evaluation, locked_at,
                              hypothesis_id=hypothesis_id)
    rows = population_rows(list(C.iter_rows(Path(tft_dir))), sources, population)
    if not rows:
        raise EligibilityLockError(
            f"no evaluation trades for hypothesis {hypothesis_id} at lock time "
            f"(family {population.get('family')!r}, windows "
            f"{[s['window'] for s in sources]}) — lock refused, listed on the "
            "run report (design failure 2: never silent)",
            phase="no-population", hypothesis_id=hypothesis_id)

    members = build_members(rows)
    per_source = []
    for src in sources:
        src_rows = [r for r in rows
                    if (not src.get("cells") or r["cell_id"] in src["cells"])
                    and _row_in_window(r, src["window"])]
        per_source.append({"source_class": src["source_class"],
                           "window": list(src["window"]),
                           "cells": sorted({r["cell_id"] for r in src_rows}),
                           "n": len(src_rows)})

    lock = {
        "schema": LOCK_SCHEMA,
        "cycle_id": cycle_id,
        "hypothesis_id": hypothesis_id,
        "locked_at_utc": locked_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "code_commit": code_commit,
        "population": population,
        "evaluation_sources": per_source,
        "registry_sha256_at_lock": (A.sha256_file(Path(registry_path))
                                    if Path(registry_path).exists() else None),
        "rr_floor_hash": rr_floor_hash,
        "members": members,
        "population_sha256": _population_sha(members, population, per_source),
        "status": "locked",
    }
    A.write_json_atomic(lock_path, lock)
    A.write_checksum_sidecar(lock_path)
    return lock, lock_path


# ---------------------------------------------------------------------------
# lock verification (attempt time — §6 enforcement)
# ---------------------------------------------------------------------------
def load_lock(path: Path) -> dict[str, Any]:
    """Load a lock artifact, verifying its integrity (sidecar + internal
    digest). A tampered/edited lock file fails LOUDLY (§6 step 2)."""
    path = Path(path)
    try:
        lock = A.verify_json_artifact(path, expected_schema=LOCK_SCHEMA)
    except A.CorruptionError as exc:
        raise EligibilityLockError(
            f"lock artifact at {path} failed integrity verification: {exc}",
            phase="lock-artifact") from exc
    expected = _population_sha(lock["members"], lock["population"],
                               lock["evaluation_sources"])
    if lock.get("population_sha256") != expected:
        raise EligibilityLockError(
            f"lock artifact at {path} carries population_sha256 "
            f"{lock.get('population_sha256')!r} but its members hash to "
            f"{expected!r} — the artifact was edited after locking",
            phase="lock-artifact")
    return lock


def verify_lock(lock: dict[str, Any], *, tft_dir: Path,
                registry_path: Path) -> list[dict[str, Any]]:
    """Re-derive the locked population from CURRENT contract rows and
    enforce the registry-growth check. Returns the population rows.

    Phases: registry-growth (§6 step 3) → re-derive (steps 1). The lock
    artifact's own integrity was verified at load (lock-artifact).
    """
    hypothesis_id = lock["hypothesis_id"]
    registry = P.load_registry(Path(registry_path))
    for src in lock["evaluation_sources"]:
        conflicts = P.evaluation_conflicts(registry, (src["window"][0], src["window"][1]))
        if conflicts:
            named = "; ".join(f"{c['cohort']}/{c['cell'] or 'cohort-span'} "
                              f"[{c['start']} .. {c['end']}] (batch {c['batch_id']})"
                              for c in conflicts)
            raise EligibilityLockError(
                f"registry grew into the locked evaluation window "
                f"{src['window']}: {named} — partition violation, affected "
                "hypotheses quarantined pending re-partitioning (§8)",
                phase="registry-growth", hypothesis_id=hypothesis_id,
                detail={"overlapping_spans": conflicts})

    expected_members = lock["members"]
    rows = population_rows(list(C.iter_rows(Path(tft_dir))),
                           lock["evaluation_sources"], lock["population"])
    observed = build_members(rows)
    expected_cells = sorted(expected_members)
    observed_cells = sorted(observed)
    if expected_cells != observed_cells:
        missing = sorted(set(expected_cells) - set(observed_cells))
        added = sorted(set(observed_cells) - set(expected_cells))
        raise EligibilityLockError(
            f"lock re-derive for hypothesis {hypothesis_id}: cell set changed "
            f"(missing {missing}, added {added}) — the eligibility population "
            "was mutated mid-cycle (§6/§8: HALT, never a silent re-baseline)",
            phase="re-derive", hypothesis_id=hypothesis_id,
            detail={"expected": expected_cells, "observed": observed_cells})
    for cell in expected_cells:
        exp, obs = expected_members[cell], observed[cell]
        if exp != obs:
            what = "membership" if exp["trade_ids_sha256"] != obs["trade_ids_sha256"] \
                else "outcomes"
            raise EligibilityLockError(
                f"lock re-derive for hypothesis {hypothesis_id}, cell {cell!r}: "
                f"{what} digest changed (expected ids {exp['trade_ids_sha256'][:12]}…/"
                f"outcomes {exp['outcomes_sha256'][:12]}… n={exp['n']}; observed ids "
                f"{obs['trade_ids_sha256'][:12]}…/outcomes {obs['outcomes_sha256'][:12]}… "
                f"n={obs['n']}) — frozen evidence mutated mid-cycle (Q9: a "
                "backdated arrival inside a locked window is a lock violation)",
                phase="re-derive", hypothesis_id=hypothesis_id,
                detail={"cell": cell, "expected": exp, "observed": obs})
    observed_sha = _population_sha(observed, lock["population"],
                                   lock["evaluation_sources"])
    if observed_sha != lock["population_sha256"]:
        raise EligibilityLockError(
            f"lock re-derive for hypothesis {hypothesis_id}: population_sha256 "
            f"{lock['population_sha256'][:12]}… != observed {observed_sha[:12]}…",
            phase="re-derive", hypothesis_id=hypothesis_id)
    return rows
