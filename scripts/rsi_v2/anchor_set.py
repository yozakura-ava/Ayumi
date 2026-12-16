"""anchor_set.py — v2-anchor-set manifest (B6-1 m2, card 217e0657).

The fail-closed v2 OOS anchor-set gate (council hardening amendment 4a;
round-2 amendments 1/3/4; round-3 amendments 1-4). The v2 chain's birth is
governed, not instructed:

* **Cycle-open fails CLOSED** unless a schema-valid, hash-consistent
  v2-anchor-set manifest exists (``gate_cycle_open``); the runner calls
  this before consuming a cycle ordinal.
* **Hash immutability governs the chain's life** (round-3 amendment 1,
  RSI2-14 discipline): every cycle-open verifies the manifest hash is
  UNCHANGED against the hash recorded by the previous cycle row — any
  change is a LOUD cycle block naming the defect-card instruction and the
  recorded-new-evidence re-anchor path. Absence → fail-closed; overwrite →
  fail-closed.
* **Manifest content is proven, not asserted** (Yuki condition): the
  manifest embeds its own boundary evidence (per-symbol boundary close
  timestamps, validated at intake through ``clean_boundary`` — the shared
  sustained-clean predicate), cites the RSI2-10 ENUMERATED anchor cells
  (``b0_gate.ANCHOR_CELL_IDS`` — all 8, with their recorded window
  anchors), and carries the round-3 governance labeling
  (Program-6/Ava authority, distinct from RSI2-10's owner-gated v1
  baseline anchor-set — no cross-approval inference) plus the first-record
  evidence requirement (watcher sustained-recovery event + freshness
  readings, per RSI2-15 auditability of the chain's birth).
* **Recording is orchestrator-run.** The ``record`` CLI is the ONLY way a
  manifest comes into existence; it refuses to overwrite an existing
  manifest (immutability by construction — re-anchoring requires recorded
  new evidence via the defect-card process, outside this build), and it
  refuses evidence that fails the sustained-clean predicate. The BUILDER
  NEVER EXECUTES RECORD and no anchor values ship in this build — the
  tests exercise the surfaces with synthetic fixtures only.

Schema ``ayumi-v2-anchor-set-manifest-v1`` (schema-versioned per the
ayumi-scorecard-v1 precedent, round-2 amendment 4):

    schema, governance{authority, distinct_from}, created_at_utc,
    predicate{module, constants...}, anchor_cells[{cell_id, window_start,
    window_end, bar_cap}], boundary_evidence{...clean_boundary...},
    first_record_evidence{watcher_event_ref, freshness_readings},
    manifest_sha256  (self hash over the canonical body minus this field)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import b0_gate as B0  # noqa: E402
from rsi_v2 import clean_boundary as CB  # noqa: E402

MANIFEST_SCHEMA = "ayumi-v2-anchor-set-manifest-v1"
#: v2 (card 13068b42, owner decision A+D 2026-11-27): the re-recorded
#: manifest carries ``baseline_cells`` — per-cell recorded aggregates,
#: trade-set + prefix hashes, and the tiered drift declarations the
#: baseline gate compares against. The self-hash contract is unchanged:
#: ``manifest_sha256`` still covers the whole canonical body minus the
#: self-hash field, recomputed at record time over the extended body.
MANIFEST_SCHEMA_V2 = "ayumi-v2-anchor-set-manifest-v2"
#: default manifest location (repo-relative to REPO_ROOT).
DEFAULT_MANIFEST_PATH = Path("data/rsi/v2-anchor-set.json")
REPO_ROOT = Path(__file__).resolve().parents[2]
#: RSI2-10 / cycle-003 recorded review carrying the anchor windows.
ANCHOR_REVIEW_DEFAULT = REPO_ROOT / "data/rsi/cycle-003-review.json"

GOVERNANCE_AUTHORITY = ("Program-6 / Ava (orchestrator-run anchor-record "
                        "action at the first sustained-clean boundary)")
GOVERNANCE_DISTINCT_FROM = ("RSI2-10 owner-gated v1 baseline anchor-set "
                            "(Owner-approved; no cross-approval inference)")


class AnchorSetError(RuntimeError):
    """Malformed / unproven anchor-set manifest (fail-loud)."""


class AnchorGateBlocked(RuntimeError):
    """Cycle-open blocked by the anchor gate (missing / invalid / replaced
    manifest). Message names the loud path + the re-anchor instruction."""


# ---------------------------------------------------------------------------
# canonical hash
# ---------------------------------------------------------------------------
def manifest_hash(payload: dict[str, Any]) -> str:
    """sha256 over the canonical body EXCLUDING ``manifest_sha256``."""
    body = {k: v for k, v in payload.items() if k != "manifest_sha256"}
    blob = json.dumps(body, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# ---------------------------------------------------------------------------
# anchor-cell citation (content proof, not mere existence)
# ---------------------------------------------------------------------------
def _anchor_cells_from_review(review_path: Path) -> list[dict[str, Any]]:
    """Extract the 8 RSI2-10 anchor cells' window anchors from the recorded
    cycle-003 review (content proof: per-cell recorded windows + bar cap)."""
    review = json.loads(Path(review_path).read_text(encoding="utf-8"))
    cells = review.get("cells")
    if not isinstance(cells, dict) or not cells:
        raise AnchorSetError(
            f"anchor review at {review_path} carries no cells to cite")
    out: list[dict[str, Any]] = []
    for cell_id in B0.ANCHOR_CELL_IDS:
        cell = cells.get(cell_id)
        if not isinstance(cell, dict):
            raise AnchorSetError(
                f"anchor review at {review_path} does not record enumerated "
                f"anchor cell {cell_id!r} — refusing a partial citation")
        bars = cell.get("bars") or {}
        if not bars.get("window_start") or not bars.get("window_end"):
            raise AnchorSetError(
                f"anchor cell {cell_id!r} lacks recorded window anchors in "
                f"{review_path} — content proof requires the windows")
        out.append({
            "cell_id": cell_id,
            "window_start": bars["window_start"],
            "window_end": bars["window_end"],
            "bar_cap": int(bars.get("bar_cap", 0) or 0),
        })
    return out


def build_manifest(*, boundary_evidence: dict[str, Any],
                   first_record_evidence: dict[str, Any],
                   review_path: Path = ANCHOR_REVIEW_DEFAULT,
                   now: datetime | None = None) -> dict[str, Any]:
    """Assemble the manifest (pure; does NOT write). Validates the boundary
    evidence through the shared predicate FIRST — an evidence-failing
    manifest is never assembled."""
    verdict = CB.evaluate_sustained_clean(boundary_evidence)
    if verdict["status"] != "ok":
        raise AnchorSetError(
            "boundary evidence fails the sustained-clean criterion "
            f"({verdict['refused_symbols']}) — refusing to assemble a "
            "manifest over an unproven boundary")
    payload: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "governance": {
            "authority": GOVERNANCE_AUTHORITY,
            "distinct_from": GOVERNANCE_DISTINCT_FROM,
        },
        "created_at_utc": (now or datetime.now(timezone.utc)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
        "predicate": {"module": "rsi_v2.clean_boundary",
                      **verdict["criterion"]},
        "anchor_cells": _anchor_cells_from_review(Path(review_path)),
        "boundary_evidence": boundary_evidence,
        "boundary_verdict": verdict,
        "first_record_evidence": first_record_evidence,
    }
    payload["manifest_sha256"] = manifest_hash(payload)
    return payload


# ---------------------------------------------------------------------------
# intake validation (runner cycle-open)
# ---------------------------------------------------------------------------
_REQUIRED_TOP = ("schema", "governance", "created_at_utc", "predicate",
                 "anchor_cells", "boundary_evidence", "boundary_verdict",
                 "first_record_evidence", "manifest_sha256")


def validate_manifest(payload: Any) -> dict[str, Any]:
    """Intake validation (round-2 amendment 3/4 + round-3 1/3/4; v2
    baseline_cells per card 13068b42): schema, governance labeling,
    enumerated-cell citation, evidence predicate, first-record evidence,
    self-hash consistency. v2 manifests additionally require the
    re-recorded ``baseline_cells`` (per-cell recorded aggregates +
    trade-set hashes + tiered declarations). Raises AnchorSetError."""
    if not isinstance(payload, dict):
        raise AnchorSetError(f"manifest is not an object: {type(payload)!r}")
    if payload.get("schema") not in (MANIFEST_SCHEMA, MANIFEST_SCHEMA_V2):
        raise AnchorSetError(
            f"manifest carries foreign schema {payload.get('schema')!r} not "
            f"in ({MANIFEST_SCHEMA!r}, {MANIFEST_SCHEMA_V2!r})")
    missing = [k for k in _REQUIRED_TOP if k not in payload]
    if missing:
        raise AnchorSetError(f"manifest missing required fields: {missing}")
    gov = payload["governance"]
    if (not isinstance(gov, dict) or not gov.get("authority")
            or "Program-6" not in str(gov.get("authority"))):
        raise AnchorSetError(
            "manifest governance must carry the Program-6/Ava authority "
            "labeling (round-3 amendment 3)")
    if not gov.get("distinct_from") or "RSI2-10" not in str(
            gov.get("distinct_from")):
        raise AnchorSetError(
            "manifest governance must state the RSI2-10 v1-baseline "
            "distinction (no cross-approval inference)")
    cited = [c.get("cell_id") for c in payload["anchor_cells"]
             if isinstance(c, dict)]
    if sorted(cited) != sorted(B0.ANCHOR_CELL_IDS):
        raise AnchorSetError(
            f"anchor_cells citation does not enumerate the RSI2-10 anchor "
            f"set {list(B0.ANCHOR_CELL_IDS)} — got {sorted(cited)} "
            "(content proof requires every cell)")
    verdict = CB.evaluate_sustained_clean(payload["boundary_evidence"])
    if verdict["status"] != "ok":
        raise AnchorSetError(
            "boundary evidence fails the sustained-clean criterion at "
            f"intake ({verdict['refused_symbols']})")
    fre = payload["first_record_evidence"]
    if (not isinstance(fre, dict) or not fre.get("watcher_event_ref")
            or not fre.get("freshness_readings")):
        raise AnchorSetError(
            "first_record_evidence must cite the watcher sustained-recovery "
            "event + freshness readings (round-3 amendment 4, RSI2-15)")
    if payload["schema"] == MANIFEST_SCHEMA_V2:
        _validate_baseline_cells(payload.get("baseline_cells"))
        sre = payload.get("re_record_evidence")
        if isinstance(sre, dict) and "supersession_count" in sre:
            count = sre["supersession_count"]
            if count == 2:
                _validate_supersession_2(sre)
            elif count != 1:
                raise AnchorSetError(
                    f"re_record_evidence.supersession_count must be 1 or 2, "
                    f"got {count!r}")
    recorded = payload["manifest_sha256"]
    if recorded != manifest_hash(payload):
        raise AnchorSetError(
            f"manifest self-hash mismatch: recorded={recorded} "
            f"actual={manifest_hash(payload)} — the manifest body was "
            "edited after recording")
    return payload


def _validate_baseline_cells(cells: Any) -> None:
    """v2 baseline_cells validation (card 13068b42 AC2): every enumerated
    anchor cell carries recorded aggregates, trade-set + prefix hashes,
    a window block, and tier-consistent declarations. IS cells must be
    tiered:false (bit-exact); OOS cells tiered:true with band-shaped
    declarations (validated through the gate's fail-closed normalizer)."""
    from rsi_v2.anchor_regression import normalize_declarations
    if not isinstance(cells, dict) or not cells:
        raise AnchorSetError(
            "v2 manifest requires a non-empty baseline_cells object")
    if sorted(cells) != sorted(B0.ANCHOR_CELL_IDS):
        raise AnchorSetError(
            f"baseline_cells does not enumerate the RSI2-10 anchor set "
            f"{list(B0.ANCHOR_CELL_IDS)} — got {sorted(cells)}")
    for cell_id, cell in cells.items():
        if not isinstance(cell, dict):
            raise AnchorSetError(
                f"baseline_cells[{cell_id!r}] is not an object")
        recorded = cell.get("recorded")
        if not isinstance(recorded, dict):
            raise AnchorSetError(
                f"baseline_cells[{cell_id!r}] requires recorded aggregates")
        for metric in ("n_trades", "expectancy_r", "profit_factor",
                       "bars_used"):
            if recorded.get(metric) is None:
                raise AnchorSetError(
                    f"baseline_cells[{cell_id!r}].recorded is missing "
                    f"{metric!r}")
        for key in ("trades_sha256", "prefix_trades_sha256"):
            if not isinstance(cell.get(key), str) or not cell.get(key):
                raise AnchorSetError(
                    f"baseline_cells[{cell_id!r}] requires a non-empty "
                    f"{key!r}")
        window = cell.get("window")
        if (not isinstance(window, dict) or not window.get("start")
                or not window.get("end")
                or not isinstance(window.get("bars_used"), int)):
            raise AnchorSetError(
                f"baseline_cells[{cell_id!r}] requires a window block "
                "(start, end, bars_used)")
        decls = cell.get("declarations")
        if not isinstance(decls, dict):
            raise AnchorSetError(
                f"baseline_cells[{cell_id!r}] requires declarations")
        if cell_id.endswith("@IS"):
            if decls.get("tiered") is not False:
                raise AnchorSetError(
                    f"baseline_cells[{cell_id!r}]: IS cells must declare "
                    "tiered=false (bit-exact, no tolerances)")
            continue
        if decls.get("tiered") is not True:
            raise AnchorSetError(
                f"baseline_cells[{cell_id!r}]: OOS cells must declare "
                "tiered=true (the A+D tiered compare)")
        try:
            normalize_declarations(cell_id, decls)
        except ValueError as exc:
            raise AnchorSetError(
                f"baseline_cells[{cell_id!r}] declarations rejected: {exc}")


#: card 600e2823 AC6: a supersession-2 manifest must record the loop
#: geometry the re-record ran under, and it must match the LIVE geometry
#: at intake (fail-closed on drift).
REQUIRED_GEOMETRY_KEYS = ("target_floor_on", "rr_floor", "stop_rule")
#: guard-removal hook for the AC7 guard matrix ONLY (never set in
#: production): True enforces live-vs-recorded geometry agreement.
_ENFORCE_LIVE_GEOMETRY = True


def _stageb_source_geometry() -> dict[str, Any]:
    """Read the stageb loop-geometry literals WITHOUT importing the
    module (card 5f62d261 design (a)). ``WINDOWS`` binds from the RSI_*
    envs at import, so a plain import inside the cycle-open gate pulled
    ``rsi_cycle_runner_stageb`` into ``sys.modules`` under the DEFAULT
    (holdout) windows — every later pin in the same interpreter was then
    a silent no-op and the baseline gate replayed OOS over the active
    holdout. The geometry constants (RR_FLOOR, TARGET_FLOOR_ON,
    STOP_RULE_NAME) are plain module literals with no env dependence, so
    parsing them out of the source is behavior-identical and keeps the
    replay module out of ``sys.modules``. A missing or un-literal
    constant fails CLOSED (AnchorSetError), never a default."""
    import ast  # noqa: PLC0415 — deliberate lazy import (std lib)
    stageb_path = (Path(__file__).resolve().parents[1]
                   / "rsi_cycle_runner_stageb.py")
    try:
        tree = ast.parse(stageb_path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        raise AnchorSetError(
            f"cannot read live geometry from {stageb_path}: {exc} — "
            "failing CLOSED (card 5f62d261 design (a): the cycle-open "
            "gate never imports the replay module)") from exc
    wanted = ("RR_FLOOR", "TARGET_FLOOR_ON", "STOP_RULE_NAME")
    found: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = (node.targets if isinstance(node, ast.Assign)
                       else [node.target])
            for target in targets:
                if (isinstance(target, ast.Name)
                        and target.id in wanted and target.id not in found
                        and node.value is not None):
                    try:
                        found[target.id] = ast.literal_eval(node.value)
                    except (ValueError, SyntaxError):
                        continue  # non-literal: fail closed below
    missing = [name for name in wanted if name not in found]
    if missing:
        raise AnchorSetError(
            f"live geometry constants {missing} not resolvable as "
            "literals in rsi_cycle_runner_stageb.py — failing CLOSED "
            "(card 5f62d261 design (a))")
    return found


def live_geometry() -> dict[str, Any]:
    """The ACTIVE loop geometry read from the stageb SOURCE without
    importing the replay module (card 5f62d261 design (a): reading the
    values at call time is preserved, but the import that made this
    function leak ``rsi_cycle_runner_stageb`` (default holdout windows)
    into ``sys.modules`` is gone; see ``_stageb_source_geometry``)."""
    consts = _stageb_source_geometry()
    return {"target_floor_on": bool(consts["TARGET_FLOOR_ON"]),
            "rr_floor": float(consts["RR_FLOOR"]),
            "stop_rule": str(consts["STOP_RULE_NAME"])}


def _sha256_shape(value: Any) -> bool:
    return (isinstance(value, str)
            and re.fullmatch(r"[0-9a-f]{64}", value) is not None)


def _validate_supersession_2(sre: dict[str, Any]) -> None:
    """Card 600e2823 Scope 4: for supersession_count == 2 refuse unless
    EVERY authorized-second-re-record field is present and well formed
    (naming the field), and the recorded geometry is well formed and
    equals the live geometry. Count-1 manifests never enter here."""
    if not _sha256_shape(sre.get("supersedes_manifest_sha256")):
        raise AnchorSetError(
            "re_record_evidence.supersedes_manifest_sha256 must be a "
            "64-hex sha256 (supersession 2)")
    card = sre.get("instruction_card")
    if not isinstance(card, str):
        raise AnchorSetError(
            "re_record_evidence.instruction_card must be a full UUID "
            "string (supersession 2)")
    try:
        parsed = uuid.UUID(card)
    except ValueError:
        raise AnchorSetError(
            f"re_record_evidence.instruction_card is not a parsable UUID: "
            f"{card!r} (supersession 2)")
    if str(parsed) != card or len(card) != 36:
        raise AnchorSetError(
            "re_record_evidence.instruction_card must be the canonical "
            f"full UUID form (xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx), got "
            f"{card!r} (supersession 2)")
    note = sre.get("instruction_note")
    if not isinstance(note, str) or not note.strip():
        raise AnchorSetError(
            "re_record_evidence.instruction_note must be a non-empty "
            "string (supersession 2)")
    if not _sha256_shape(sre.get("archive_sha256")):
        raise AnchorSetError(
            "re_record_evidence.archive_sha256 must be a 64-hex sha256 "
            "(supersession 2)")
    archive_path = sre.get("archive_path")
    if not isinstance(archive_path, str) or not archive_path.strip():
        raise AnchorSetError(
            "re_record_evidence.archive_path must be a non-empty path "
            "string (supersession 2)")
    commit = sre.get("code_commit")
    if not (isinstance(commit, str)
            and re.fullmatch(r"[0-9a-f]{40}", commit) is not None):
        raise AnchorSetError(
            "re_record_evidence.code_commit must be a 40-hex git commit "
            "(supersession 2)")
    geometry = sre.get("geometry")
    if not isinstance(geometry, dict):
        raise AnchorSetError(
            "re_record_evidence.geometry must be an object (supersession 2)")
    for key in REQUIRED_GEOMETRY_KEYS:
        if key not in geometry:
            raise AnchorSetError(
                f"re_record_evidence.geometry is missing {key!r} "
                "(supersession 2)")
    if geometry["target_floor_on"] is not True:
        raise AnchorSetError(
            "re_record_evidence.geometry.target_floor_on must be True for "
            "a supersession-2 record (the floor is ON; card f573b7e9)")
    if geometry.get("rr_floor") != 1.5:
        raise AnchorSetError(
            "re_record_evidence.geometry.rr_floor must be 1.5 (the owner "
            "K7 floor)")
    if (not isinstance(geometry.get("stop_rule"), str)
            or not geometry["stop_rule"].strip()):
        raise AnchorSetError(
            "re_record_evidence.geometry.stop_rule must be a non-empty "
            "stop-rule name")
    if _ENFORCE_LIVE_GEOMETRY:
        live = live_geometry()
        for key in REQUIRED_GEOMETRY_KEYS:
            if geometry[key] != live[key]:
                raise AnchorSetError(
                    f"re_record_evidence.geometry.{key}="
                    f"{geometry[key]!r} differs from the live geometry "
                    f"{live[key]!r} — refusing a re-record taken under "
                    "different loop geometry (card 600e2823 AC6)")


def build_manifest_v2(*, boundary_evidence: dict[str, Any],
                      first_record_evidence: dict[str, Any],
                      baseline_cells: dict[str, dict[str, Any]],
                      re_record_evidence: dict[str, Any],
                      now: datetime | None = None) -> dict[str, Any]:
    """Assemble the v2 re-recorded manifest (pure; does NOT write).
    Card 13068b42 AC2 — the owner-gated out-of-cycle re-record's write
    surface. Validates the boundary evidence through the shared
    sustained-clean predicate and the baseline cells through
    ``_validate_baseline_cells`` FIRST; carries the superseded v1 hash +
    the re-record evidence (replay artifact digests + governance) inside
    the hashed body, so the chain's birth stays auditable."""
    verdict = CB.evaluate_sustained_clean(boundary_evidence)
    if verdict["status"] != "ok":
        raise AnchorSetError(
            "boundary evidence fails the sustained-clean criterion "
            f"({verdict['refused_symbols']}) — refusing to assemble a "
            "manifest over an unproven boundary")
    provisional: dict[str, Any] = {"schema": MANIFEST_SCHEMA_V2,
                                   "baseline_cells": baseline_cells}
    _validate_baseline_cells(baseline_cells)
    if not isinstance(re_record_evidence, dict):
        raise AnchorSetError("re_record_evidence must be an object")
    for key in ("executed_at_utc", "governance", "run_dir_a",
                "run_dir_b", "supersedes_manifest_sha256"):
        if not re_record_evidence.get(key):
            raise AnchorSetError(
                f"re_record_evidence requires {key!r}")
    payload: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA_V2,
        "governance": {
            "authority": GOVERNANCE_AUTHORITY,
            "distinct_from": GOVERNANCE_DISTINCT_FROM,
        },
        "created_at_utc": (now or datetime.now(timezone.utc)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
        "predicate": {"module": "rsi_v2.clean_boundary",
                      **verdict["criterion"]},
        "anchor_cells": [
            {"cell_id": cid,
             "window_start": baseline_cells[cid]["window"]["start"],
             "window_end": baseline_cells[cid]["window"]["end"],
             "bar_cap": int(baseline_cells[cid]["window"].get("bar_cap", 0) or 0)}
            for cid in sorted(baseline_cells)
        ],
        "baseline_cells": baseline_cells,
        "boundary_evidence": boundary_evidence,
        "boundary_verdict": verdict,
        "first_record_evidence": first_record_evidence,
        "re_record_evidence": re_record_evidence,
    }
    payload["manifest_sha256"] = manifest_hash(payload)
    return payload


def load_manifest(path: Path) -> dict[str, Any]:
    """Read + intake-validate the manifest from disk."""
    path = Path(path)
    if not path.exists():
        raise AnchorGateBlocked(
            f"v2-anchor-set manifest missing at {path} — cycle-open fails "
            "CLOSED (hardening amendment 4a): no anchor set, no cycle")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AnchorGateBlocked(
            f"v2-anchor-set manifest at {path} is not valid JSON ({exc}) — "
            "cycle-open fails CLOSED") from exc
    try:
        return validate_manifest(payload)
    except AnchorSetError as exc:
        raise AnchorGateBlocked(
            f"v2-anchor-set manifest at {path} rejected at intake: {exc} — "
            "cycle-open fails CLOSED (defect-card instruction: record the "
            "new evidence + re-anchor via the orchestrator-run "
            "anchor-record action)") from exc


def gate_cycle_open(manifest_path: Path, prior_hash: str | None = None
                    ) -> tuple[dict[str, Any], str]:
    """The runner's cycle-open gate. Returns (manifest, current hash); a
    hash different from ``prior_hash`` (the hash recorded on the previous
    cycle row) is a LOUD block — absence-fail-closed governs the chain's
    birth, hash-unchanged governs its life (round-3 amendment 1)."""
    manifest = load_manifest(Path(manifest_path))
    current = manifest["manifest_sha256"]
    if prior_hash is not None and current != prior_hash:
        raise AnchorGateBlocked(
            "v2-anchor-set manifest hash CHANGED since the previous cycle "
            f"(recorded={prior_hash} current={current}) — LOUD cycle block "
            "(round-3 amendment 1 / RSI2-14 discipline): file a defect card "
            "and re-anchor with recorded new evidence via the "
            "orchestrator-run anchor-record action; never proceed on a "
            "silently replaced anchor set")
    return manifest, current


# ---------------------------------------------------------------------------
# orchestrator-run chain hand-off (card ca88b010): after an authorized
# supersession the manifest hash changed on purpose; the gate (UNCHANGED,
# round-3 amendment 1) then blocks every cycle until the chain itself
# carries the new hash. ``rechain`` is the ONLY path that does so — it
# appends exactly one ``anchor-rechained`` row through the runner's
# append_row, under ledger_append_lock, with every condition evaluated
# INSIDE the lock immediately before the append. The builder never runs
# it against the live ledger (fixtures only; the orchestrator runs it
# post-merge under the defect card).
# ---------------------------------------------------------------------------
class ChainHandoffRefused(RuntimeError):
    """The chain hand-off was REFUSED before any write (card ca88b010).
    Each refusal names its reason; the ledger is never touched."""


def _validate_instruction(instruction_card: Any,
                          instruction_note: Any) -> None:
    """Condition (e): the instruction card is a full canonical UUID and
    the note is a non-empty string (naming which one is malformed)."""
    if not isinstance(instruction_card, str):
        raise ChainHandoffRefused(
            "instruction_card must be a string (a full canonical UUID)")
    try:
        parsed = uuid.UUID(instruction_card)
    except ValueError:
        raise ChainHandoffRefused(
            f"instruction_card is not a parsable UUID: "
            f"{instruction_card!r}") from None
    if str(parsed) != instruction_card or len(instruction_card) != 36:
        raise ChainHandoffRefused(
            "instruction_card must be the canonical full UUID form "
            f"(xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx), got "
            f"{instruction_card!r}")
    if not isinstance(instruction_note, str) or not instruction_note.strip():
        raise ChainHandoffRefused(
            "instruction_note must be a non-empty string")


def _resolve_archive(path_str: str) -> Path:
    """The manifest's ``archive_path`` may be repo-relative (the live
    record's shape) or absolute (fixtures)."""
    candidate = Path(path_str)
    if candidate.is_absolute():
        return candidate
    return REPO_ROOT / candidate


def build_rechain_row(*, from_hash: str, to_hash: str,
                      instruction_card: str, instruction_note: str,
                      code_commit: str, manifest_ref: str,
                      now: Any = None) -> dict[str, Any]:
    """One anchor-rechained row: the runner's row schema (native for
    ledger_migration.classify_line), runner row_id convention, env-free
    canonical body, wall clock only in the header field. Consumes NO
    cycle ordinal."""
    from rsi_v2 import cycle_runner as CR  # local: avoids the import cycle
    row: dict[str, Any] = {
        "schema": CR.CYCLE_LEDGER_SCHEMA,
        "kind": CR.KIND_RECHAIN,
        "from_hash": from_hash,
        "to_hash": to_hash,
        "instruction_card": instruction_card,
        "instruction_note": instruction_note,
        "code_commit": code_commit,
        "manifest_ref": manifest_ref,
        "completed_at_utc": CR._iso(now),
    }
    row["row_id"] = CR.row_id(CR.canonical_row_body(row))
    return row


def rechain(*, manifest_path: Path, cycle_ledger_path: Path,
            instruction_card: str, instruction_note: str,
            code_commit: str | None = None, now: Any = None,
            cli_to_hash: str | None = None) -> dict[str, Any]:
    """Move the cycle chain from the superseded anchor hash to the
    authorized re-recorded one (card ca88b010). Appends EXACTLY ONE row
    of kind ``anchor-rechained`` through the runner's ``append_row`` —
    the same locked read + atomic rewrite + checksum sidecar as every
    other ledger append.

    All conditions (a)-(f) are evaluated INSIDE ``ledger_append_lock``,
    immediately before the append (check-then-act closed: conditions (c)
    and (d) are re-read from the ledger under the lock, so a concurrent
    append landing before the write makes this refuse, never double-
    append). Every refusal fires BEFORE any write and names its reason.

    ``cli_to_hash`` (the optional ``--to-hash`` CLI value) is NEVER
    trusted: ``to_hash`` is recomputed from the manifest on disk at
    rechain time (condition b); the CLI value is accepted for
    compatibility and ignored.
    """
    from rsi_v2 import cycle_runner as CR  # local: avoids the import cycle
    ledger = Path(cycle_ledger_path)
    manifest_path = Path(manifest_path)
    # Cheap early instruction check (pre-lock, still pre-write); the
    # authoritative check re-runs inside the lock.
    _validate_instruction(instruction_card, instruction_note)
    commit = code_commit or CR._git_commit()
    with CR.ledger_append_lock(ledger):
        rows = CR.read_ledger(ledger)
        # Retry safety (Tomoe advisory): an existing checksum-sidecar
        # mismatch means the ledger is corrupt — refuse, never extend it.
        sidecar = Path(str(ledger) + ".sha256")
        if sidecar.exists():
            recorded = sidecar.read_text(encoding="utf-8").split()[0]
            actual = A.sha256_file(ledger)
            if recorded != actual:
                raise ChainHandoffRefused(
                    f"ledger checksum sidecar mismatch at {ledger}: "
                    f"recorded={recorded} actual={actual} — refusing to "
                    "append to a corrupt ledger")
        # (a) the manifest on disk validates as supersession 2 with full
        #     provenance (intake validator incl. self-hash consistency)
        try:
            payload = json.loads(
                manifest_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ChainHandoffRefused(
                f"manifest unreadable at {manifest_path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise ChainHandoffRefused(
                f"manifest at {manifest_path} is not valid JSON: "
                f"{exc}") from exc
        try:
            validate_manifest(payload)
        except AnchorSetError as exc:
            raise ChainHandoffRefused(
                "manifest is not a valid supersession-2 record: "
                f"{exc}") from exc
        if payload.get("schema") != MANIFEST_SCHEMA_V2:
            raise ChainHandoffRefused(
                f"manifest schema is {payload.get('schema')!r}, not "
                f"{MANIFEST_SCHEMA_V2!r} — a hand-off moves an authorized "
                "supersession-2 record only")
        sre = payload.get("re_record_evidence")
        if not isinstance(sre, dict) or sre.get("supersession_count") != 2:
            raise ChainHandoffRefused(
                "manifest re_record_evidence.supersession_count must be 2 "
                f"(got {sre.get('supersession_count') if isinstance(sre, dict) else 'missing'!r})"
                " — the hand-off carries an authorized SECOND re-record")
        # (b) to_hash recomputed from the manifest on disk; any --to-hash
        #     on the command line is ignored, never trusted.
        to_hash = manifest_hash(payload)
        if to_hash != payload.get("manifest_sha256"):
            raise ChainHandoffRefused(
                "manifest self-hash mismatch at rechain time: recorded="
                f"{payload.get('manifest_sha256')} recomputed={to_hash}")
        # (e) instruction card full canonical UUID + non-empty note
        _validate_instruction(instruction_card, instruction_note)
        # (c) the chain is exactly one manifest behind: the anchor hash of
        #     the LAST row of kind cycle equals the superseded hash.
        executed = CR.cycle_rows(rows)
        if not executed:
            raise ChainHandoffRefused(
                f"cycle ledger at {ledger} carries no cycle row — nothing "
                "to hand off")
        current = (executed[-1].get("anchor") or {}).get("manifest_sha256")
        if current != sre.get("supersedes_manifest_sha256"):
            raise ChainHandoffRefused(
                "chain is not exactly one manifest behind: current chain "
                f"hash={current!r} != re_record_evidence."
                f"supersedes_manifest_sha256="
                f"{sre.get('supersedes_manifest_sha256')!r}")
        # (d) no second hand-off for the same to_hash (re-read UNDER the
        #     lock — a concurrent rechain that landed first makes this
        #     refuse instead of double-appending)
        for row in rows:
            if (row.get("kind") == CR.KIND_RECHAIN
                    and row.get("to_hash") == to_hash):
                raise ChainHandoffRefused(
                    f"a hand-off for to_hash {to_hash} already exists "
                    f"(row_id={row.get('row_id')}) — a second hand-off "
                    "for the same hash refuses")
        # (f) the archive named in the manifest exists and its sha256
        #     equals archive_sha256
        archive = _resolve_archive(str(sre.get("archive_path") or ""))
        if not archive.exists():
            raise ChainHandoffRefused(
                f"archive missing at {archive} — refusing a hand-off "
                "whose superseded record is not archived")
        archive_sha = A.sha256_file(archive)
        if archive_sha != sre.get("archive_sha256"):
            raise ChainHandoffRefused(
                f"archive hash mismatch at {archive}: recorded="
                f"{sre.get('archive_sha256')} actual={archive_sha}")
        row = build_rechain_row(
            from_hash=str(current), to_hash=to_hash,
            instruction_card=instruction_card,
            instruction_note=instruction_note, code_commit=commit,
            manifest_ref=CR._repo_rel(manifest_path), now=now)
        CR.append_row(ledger, row, _locked=True)
        return {"status": "ok", "ledger": str(ledger),
                "row_id": row["row_id"], "from_hash": str(current),
                "to_hash": to_hash, "instruction_card": instruction_card}


def _cmd_rechain(args: argparse.Namespace) -> int:
    # args.to_hash is accepted on the command line and DELIBERATELY
    # ignored (card ca88b010 condition b): the hash comes from the
    # manifest on disk, recomputed at rechain time.
    try:
        result = rechain(
            manifest_path=Path(args.manifest),
            cycle_ledger_path=Path(args.cycle_ledger),
            instruction_card=args.instruction_card,
            instruction_note=args.instruction_note,
            cli_to_hash=args.to_hash)
    except ChainHandoffRefused as exc:
        print(f"[anchor-set] REFUSED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


# ---------------------------------------------------------------------------
# orchestrator-run record action (the ONLY write surface; NEVER run by the
# builder — no anchor values ship in this build)
# ---------------------------------------------------------------------------
def _cmd_record(args: argparse.Namespace) -> int:
    out = Path(args.out)
    if out.exists():
        print(f"[anchor-set] REFUSED: manifest already exists at {out} — "
              "immutability by construction; re-anchoring requires recorded "
              "new evidence via the defect-card process", file=sys.stderr)
        return 1
    evidence = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
    first = json.loads(Path(args.first_record_evidence).read_text(
        encoding="utf-8"))
    try:
        payload = build_manifest(boundary_evidence=evidence,
                                 first_record_evidence=first,
                                 review_path=Path(args.review))
    except AnchorSetError as exc:
        print(f"[anchor-set] REFUSED: {exc}", file=sys.stderr)
        return 1
    A.write_json_atomic(out, payload)
    A.write_checksum_sidecar(out)
    print(json.dumps({"manifest": str(out),
                      "manifest_sha256": payload["manifest_sha256"]},
                     sort_keys=True))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    try:
        manifest, current = gate_cycle_open(
            Path(args.manifest),
            prior_hash=(args.prior_hash or None))
    except AnchorGateBlocked as exc:
        print(f"[anchor-set] BLOCKED: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"status": "ok",
                      "manifest_sha256": current,
                      "authority": manifest["governance"]["authority"]},
                     sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="v2-anchor-set manifest (record is ORCHESTRATOR-RUN; "
                    "the builder never records)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser(
        "record", help="record the manifest from sustained-clean evidence "
                       "(orchestrator-run; refuses overwrite + unproven "
                       "evidence)")
    rec.add_argument("--evidence", required=True,
                     help="sustained-clean boundary evidence JSON")
    rec.add_argument("--first-record-evidence", required=True,
                     help="first-record evidence JSON (watcher event + "
                          "freshness readings)")
    rec.add_argument("--out", default=str(REPO_ROOT / DEFAULT_MANIFEST_PATH))
    rec.add_argument("--review", default=str(ANCHOR_REVIEW_DEFAULT))
    rec.set_defaults(fn=_cmd_record)
    ver = sub.add_parser("verify", help="intake-verify + hash-immutability "
                                        "check (cycle-open semantics)")
    ver.add_argument("--manifest", required=True)
    ver.add_argument("--prior-hash", default=None)
    ver.set_defaults(fn=_cmd_verify)
    re_ = sub.add_parser(
        "rechain", help="chain hand-off: append one anchor-rechained row "
                        "moving the cycle chain to an authorized "
                        "supersession-2 manifest hash (ORCHESTRATOR-RUN; "
                        "all conditions checked under the append lock; "
                        "--to-hash is accepted and ignored — the hash is "
                        "recomputed from the manifest on disk)")
    re_.add_argument("--manifest", required=True,
                     help="the re-recorded supersession-2 manifest")
    re_.add_argument("--cycle-ledger", required=True,
                     help="the cycle ledger to append the hand-off row to")
    re_.add_argument("--instruction-card", required=True,
                     help="the authorizing instruction card (full UUID)")
    re_.add_argument("--instruction-note", required=True,
                     help="the authorizing instruction note (non-empty)")
    re_.add_argument("--to-hash", default=None,
                     help="accepted and IGNORED (the to_hash is recomputed "
                          "from the manifest on disk; card ca88b010 b)")
    re_.set_defaults(fn=_cmd_rechain)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
