"""tft_trade_v1 builder (card 604bc6e7 m2, RSI2-4 + RSI2-16 + RSI2-15).

Assembles the Trade Feature Table from a replay run's per-trade artifacts:

  * ingestion verifies integrity BEFORE accepting rows (RSI2-15): the run
    manifest is verified on read, each cell's trades artifact is
    checksum-verified against BOTH the manifest and its sidecar, and the
    cell's COMPLETE marker must verify — a corrupt cell REFUSES the build
    (fail-loud), it never contributes approximate rows.
  * per cell, the B0 gate is RE-checked (``rsi_v2.b0_gate.assert_tft_admissible``)
    — defense in depth for AC8: approximate/lost/unclassified cells cannot
    enter the TFT even via a hand-built per-trade artifact.
  * halted cells (status "halted" in the run manifest) are refused loudly.
  * rows must carry populated features/provenance sections (the m1 reserved
    sections); empty sections are a build failure, not a silent empty table.
  * RSI2-16 missingness policy: per cohort (= cell) coverage per feature
    group (share of non-blocked provenance); groups under the 80% floor are
    EXCLUDED from mining for that cohort and REPORTED in the header —
    never silent. Blocked reasons are carried in ``provenance_notes``.

Output (read by consumers through ``rsi_v2.contract``):
    <out_dir>/tft_header.json
    <out_dir>/tft_trade_v1.jsonl
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rsi_v2 import artifacts as A
from rsi_v2 import b0_gate, emission
from rsi_v2 import contract as C

COVERAGE_FLOOR = C.COVERAGE_FLOOR


class TftBuildError(RuntimeError):
    """Loud build refusal (integrity, admissibility, or shape failure)."""


def _is_blocked(flag: str) -> bool:
    return flag == "blocked" or flag.startswith("blocked:")


def _coverage_for_rows(rows: list[dict], groups: list[str]) -> dict[str, float]:
    """Share of rows whose provenance is NOT blocked, per feature group."""
    n = len(rows)
    if n == 0:
        return {g: 0.0 for g in groups}
    out = {}
    for g in groups:
        present = sum(1 for r in rows if not _is_blocked(r["provenance"].get(g, "blocked")))
        out[g] = present / n
    return out


def build_tft(*, run_dir: Path, out_dir: Path, repo_root: Path,
              b0_manifest_path: Path | None = None,
              cohorts: list[str] | None = None) -> dict[str, Any]:
    """Build the tft_trade_v1 table from a verified replay run.

    ``cohorts`` (optional) restricts the build to specific cell ids; default
    is every cell the run manifest reports as run/reused. Returns the header.
    """
    run_dir = Path(run_dir)
    manifest = A.verify_run_manifest(run_dir / "run_manifest.json")

    from rsi_v2.features import PROVENANCE_KEYS

    cell_status = manifest.get("cells", {})
    if cohorts is None:
        # account for EVERY cell in the run: run/reused cells are ingestion
        # candidates; everything else (halted, quarantine) is recorded as a
        # refusal in the header — the report is complete, never silent
        cohorts = sorted(cell_status.keys())

    accepted: list[dict[str, Any]] = []
    cell_records: dict[str, Any] = {}
    refused: list[dict[str, Any]] = []

    for cid in cohorts:
        rec = cell_status.get(cid)
        if rec is None:
            raise TftBuildError(f"cell {cid} absent from the run manifest")
        if rec.get("status") not in ("run", "reused"):
            refused.append({"cell": cid,
                            "reason": f"status={rec.get('status')}: {rec.get('reason')}"})
            continue
        # AC8 defense in depth: B0 admissibility re-checked at ingestion
        gate_source = b0_gate.assert_tft_admissible(
            cid, b0_manifest_path=b0_manifest_path, repo_root=repo_root)
        cell_dir = run_dir / "cells" / cid
        trades_path = cell_dir / emission.TRADES_ARTIFACT_NAME
        try:
            payload = emission.load_cell_rows(
                trades_path, expected_sha256=rec.get("trades_sha256"))
            marker = A.read_complete_marker(cell_dir)
        except A.CorruptionError as exc:
            raise TftBuildError(f"cell {cid} FAILED integrity verification "
                                f"(TFT refuses the run): {exc}") from exc
        if marker is None or marker.get("artifact_sha256") != rec.get("trades_sha256"):
            raise TftBuildError(
                f"cell {cid}: completion marker missing or does not match the "
                "manifest checksum — refusing unverifiable rows")
        rows = payload.get("rows", [])
        if not rows:
            refused.append({"cell": cid, "reason": "zero trade rows (nothing to ingest)"})
            continue
        # m1 artifacts carry reserved sections; a row without populated
        # features is an emission bug, not an empty feature set (fail-loud)
        for r in rows:
            if not r.get("features") or not r.get("provenance"):
                raise TftBuildError(
                    f"cell {cid} row {r.get('trade_id')!r}: empty features/provenance "
                    "sections — emission failed to attach features (refusing)")
        out_rows = []
        for r in rows:
            row = dict(r)
            row["schema"] = C.TFT_SCHEMA
            out_rows.append(row)
        accepted.append({"cell": cid, "rows": out_rows,
                         "gate_source": gate_source,
                         "trades_sha256": rec.get("trades_sha256")})
        cell_records[cid] = {"row_count": len(out_rows),
                             "trades_sha256": rec.get("trades_sha256"),
                             "gate_source": gate_source}

    if not accepted:
        raise TftBuildError(f"no admissible rows for cohorts {cohorts} "
                            f"(refused: {refused}) — TFT not built")

    # -- coverage + exclusion (RSI2-16) -------------------------------------
    coverage: dict[str, dict[str, float]] = {}
    excluded: dict[str, list[str]] = {}
    blocked_reasons: dict[str, str] = {}
    for entry in accepted:
        cid = entry["cell"]
        cov = _coverage_for_rows(entry["rows"], list(PROVENANCE_KEYS))
        coverage[cid] = {g: round(v, 4) for g, v in cov.items()}
        excluded[cid] = sorted(g for g, v in cov.items() if v < COVERAGE_FLOOR)
        # collect one representative blocked reason per excluded group
        for g in excluded[cid]:
            for r in entry["rows"]:
                flag = r["provenance"].get(g, "")
                if _is_blocked(flag):
                    blocked_reasons[g] = flag if ":" in flag else "blocked"
                    break

    n_rows = sum(len(e["rows"]) for e in accepted)
    header = {
        "schema": C.HEADER_SCHEMA,
        "tft_schema": C.TFT_SCHEMA,
        "built_from_run": manifest.get("run_id"),
        "run_manifest_sha256": A.sha256_file(run_dir / "run_manifest.json"),
        "code_commit": manifest.get("code_commit"),
        "coverage_floor": COVERAGE_FLOOR,
        "coverage": coverage,
        "excluded_features": excluded,
        "provenance_notes": {
            **blocked_reasons,
            "grammar": "primary | fallback:<citation> | blocked (RSI2-16)",
            "note": "coverage = share of non-blocked provenance per feature group "
                    "within the cohort (cell); groups under the floor are EXCLUDED "
                    "from mining for that cohort and reported here (never silent)",
        },
        "feature_provenance_keys": list(PROVENANCE_KEYS),
        "cells": cell_records,
        "refused_cells": refused,
        "row_count": n_rows,
    }

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows_blob = "".join(
        json.dumps(r, sort_keys=True) + "\n" for e in accepted for r in e["rows"])
    A.write_atomic(out_dir / C.TFT_ROWS_NAME, rows_blob.encode("utf-8"))
    A.write_json_atomic(out_dir / C.TFT_HEADER_NAME, header)
    A.write_checksum_sidecar(out_dir / C.TFT_ROWS_NAME)
    A.write_checksum_sidecar(out_dir / C.TFT_HEADER_NAME)
    return header
