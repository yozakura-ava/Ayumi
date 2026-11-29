"""B0 coverage-manifest gate (RSI2-3 / AC8): replay honors B0.

Only exactly-replayable cells re-run; approximate/lost cells never enter the
TFT — enforced in code, not convention:

  1. ``plan_cells`` refuses to PLAN a replay for any cell not classified
     ``exactly-replayable`` by an accepted gate input.
  2. ``assert_tft_admissible`` is called by the TFT builder per cell;
     it re-checks the classification at ingestion (defense in depth), so an
     approximate/lost cell cannot enter the TFT even via a hand-built
     per-trade artifact.

Gate inputs (accepted sources, each cited on the plan):
  * the B0 coverage manifest (card: Satsuki B0, "follows in same wave; code
    may land first with the gate reading the manifest path"). Expected schema
    ``ayumi-b0-coverage-manifest-v1``: {"schema", "cells": {cell_id:
    {"classification": "exactly-replayable"|"approximate"|"lost",
     "freeze_citation": ...}}}. The path is caller-supplied (default
    ``data/rsi/b0_coverage_manifest.json``); a malformed/absent manifest is a
    FAIL-CLOSED gate for factory cells. Schema semantics agreed for B0's
    author are documented here and in the B1 postmortem.
  * the recorded cycle-005 baseline regression
    (``data/rsi/cycle-005-baseline-regression.json``, schema
    ``ayumi-rsi-cycle5-baseline-regression-v1``, verdict PASS, 0-tolerance):
    the spec's own exact-reproduction precedent (RSI2-10 cites it). It
    certifies EXACTLY the 8 anchor cells ``{kz-adx,dc-rsi,sq-vol,lbo}@{IS,
    OOS}``. This allowance exists so B1's anchor regression can run before
    B0 lands; it cites the recorded artifact, it never widens the set.

Fail-closed: if neither input covers a requested cell, the cell is NOT
planned — the error names the missing gate input (manifest §9: B0 semantics
unclear at gate-authoring time is a named stop, but absent-B0 with the
recorded precedent available for anchors is handled here without stopping).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

B0_SCHEMA = "ayumi-b0-coverage-manifest-v1"
C5_SCHEMA = "ayumi-rsi-cycle5-baseline-regression-v1"
C5_DEFAULT_PATH = "data/rsi/cycle-005-baseline-regression.json"
B0_DEFAULT_PATH = "data/rsi/b0_coverage_manifest.json"

EXACT = "exactly-replayable"
APPROX = "approximate"
LOST = "lost"
CLASSIFICATIONS = (EXACT, APPROX, LOST)

#: RSI2-10 anchor set: the 8 recorded baseline cells.
ANCHOR_FAMILIES = ("kz-adx", "dc-rsi", "sq-vol", "lbo")
ANCHOR_WINDOWS = ("IS", "OOS")
ANCHOR_CELL_IDS = tuple(f"{fam}@{win}" for fam in ANCHOR_FAMILIES for win in ANCHOR_WINDOWS)


class B0GateError(RuntimeError):
    """Fail-closed gate refusal (never a silent skip)."""


def load_b0_manifest(path: Path) -> dict[str, dict[str, Any]]:
    """Load + validate a B0 coverage manifest; return {cell_id: record}.

    Validation is structural: schema string, classification vocabulary,
    freeze citation presence. Anything else raises B0GateError (fail-closed).
    """
    path = Path(path)
    if not path.exists():
        raise B0GateError(
            f"B0 coverage manifest missing at {path} — factory-cell replay is "
            f"FAIL-CLOSED until B0 lands (only the 8 RSI2-10 anchor cells may "
            f"replay via the recorded cycle-005 precedent)")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise B0GateError(f"B0 manifest at {path} is not valid JSON: {exc}") from exc
    if payload.get("schema") != B0_SCHEMA:
        raise B0GateError(
            f"B0 manifest {path}: expected schema {B0_SCHEMA!r}, "
            f"got {payload.get('schema')!r} — B0 semantics renegotiation needed "
            f"(manifest §9 escalation trigger)")
    cells = payload.get("cells")
    if not isinstance(cells, dict) or not cells:
        raise B0GateError(f"B0 manifest {path}: 'cells' must be a non-empty object")
    for cell_id, rec in cells.items():
        if not isinstance(rec, dict):
            raise B0GateError(f"B0 manifest {path}: cell {cell_id} record must be an object")
        cls = rec.get("classification")
        if cls not in CLASSIFICATIONS:
            raise B0GateError(
                f"B0 manifest {path}: cell {cell_id} classification {cls!r} not in "
                f"{CLASSIFICATIONS}")
        if not str(rec.get("freeze_citation", "")).strip():
            raise B0GateError(
                f"B0 manifest {path}: cell {cell_id} lacks a freeze_citation "
                f"(RSI2-2 requires the recorded freeze to be cited)")
    return cells


def load_c5_precedent(repo_root: Path, path: Path | None = None) -> list[str]:
    """Return the 8 anchor cell ids certified exact-replayable by the recorded
    cycle-005 regression, verifying verdict == PASS and the 0-tolerance mode."""
    path = Path(path) if path else Path(repo_root) / C5_DEFAULT_PATH
    if not path.exists():
        raise B0GateError(f"cycle-005 regression record missing: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schema") != C5_SCHEMA:
        raise B0GateError(f"{path}: expected schema {C5_SCHEMA!r}")
    if payload.get("verdict") != "PASS":
        raise B0GateError(
            f"{path}: recorded verdict is {payload.get('verdict')!r} — the "
            f"precedent certifies exact replay only on PASS")
    if "0" not in str(payload.get("tolerance", "")):
        raise B0GateError(f"{path}: tolerance is not 0-tolerance")
    cells = payload.get("cells", {})
    certified = sorted(k for k, v in cells.items() if v.get("match", {}).get("all") is True)
    expected = sorted(ANCHOR_CELL_IDS)
    if certified != expected:
        raise B0GateError(
            f"{path}: certified cells {certified} != the enumerated RSI2-10 anchor "
            f"set {expected} — precedent allowance refuses to widen")
    return certified


def plan_cells(requested: list[str], *, b0_manifest_path: Path | None,
               repo_root: Path, c5_path: Path | None = None) -> dict[str, Any]:
    """Resolve the replay plan for ``requested`` cell ids (fail-closed).

    Returns {"planned": [...], "refused": [{cell, reason, classification,
    gate_source}], "gate_sources": {...}} — ``planned`` carries only cells
    classified exactly-replayable by an accepted input; everything else is
    refused WITH its classification and the gate source consulted.
    """
    planned: list[str] = []
    refused: list[dict[str, Any]] = []
    gate_sources: dict[str, str] = {}

    b0_cells: dict[str, dict[str, Any]] = {}
    if b0_manifest_path is not None and Path(b0_manifest_path).exists():
        b0_cells = load_b0_manifest(b0_manifest_path)
        gate_sources["b0"] = str(b0_manifest_path)

    for cell_id in requested:
        if cell_id in b0_cells:
            cls = b0_cells[cell_id]["classification"]
            if cls == EXACT:
                planned.append(cell_id)
                gate_sources.setdefault(f"cell:{cell_id}", "b0-manifest")
            else:
                refused.append({"cell": cell_id, "classification": cls,
                                "gate_source": "b0-manifest",
                                "reason": f"B0 classified {cls}; approximate/lost "
                                          f"cells never replay (RSI2-3)"})
            continue
        if cell_id in ANCHOR_CELL_IDS:
            # Recorded-precedent allowance (cited, never widened).
            certified = load_c5_precedent(repo_root, c5_path)
            if cell_id in certified:
                planned.append(cell_id)
                gate_sources.setdefault(f"cell:{cell_id}",
                                        "recorded cycle-005 0-tolerance regression PASS "
                                        f"({C5_DEFAULT_PATH})")
                continue
            refused.append({"cell": cell_id, "classification": "not-certified",
                            "gate_source": "cycle-005-precedent",
                            "reason": "anchor cell not certified by the recorded "
                                      "regression; B0 manifest also absent"})
            continue
        refused.append({"cell": cell_id, "classification": "unclassified",
                        "gate_source": "none",
                        "reason": "no B0 manifest entry and not an RSI2-10 anchor "
                                  "cell — fail-closed (provide the B0 manifest)"})

    return {"planned": planned, "refused": refused, "gate_sources": gate_sources}


def assert_tft_admissible(cell_id: str, *, b0_manifest_path: Path | None,
                          repo_root: Path, c5_path: Path | None = None) -> str:
    """Re-check at TFT ingestion that ``cell_id`` is exactly-replayable.

    Defense in depth for AC8: the TFT builder calls this per cell before
    accepting rows. Returns the gate source string; raises B0GateError when
    the cell is approximate/lost/unclassified.
    """
    plan = plan_cells([cell_id], b0_manifest_path=b0_manifest_path,
                      repo_root=repo_root, c5_path=c5_path)
    if plan["planned"]:
        return plan["gate_sources"].get(f"cell:{cell_id}", "b0-manifest")
    rec = plan["refused"][0] if plan["refused"] else {}
    raise B0GateError(
        f"TFT ingestion refused for {cell_id}: {rec.get('reason', 'not '
        'exactly-replayable')} (classification={rec.get('classification')!r})")
