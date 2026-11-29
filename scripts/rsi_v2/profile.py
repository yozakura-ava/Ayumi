"""ayumi-rsi-profile-v1 writer (B2-2, §7): ranked profile + provenance.

Emits ``<out_dir>/profile-<batch_id>.json`` (+ checksum sidecar, atomic,
B1 artifact discipline). Exact §7 shape:

* header-only wall clock (``created_utc``) — the BODY is wall-clock-free
  (NFR-1): a re-run of the same inputs is byte-identical after the header
  field is normalized (the determinism test hashes the body).
* per-split records carry raw + family-wise p, the H1/H2 flag, and full
  provenance (cells, windows, counts, partition record hash).
* ``ranked_losers`` / ``ranked_survivors``: calibration-PASS splits of the
  respective direction, stable FIRST, then |effect_r| desc (deterministic
  split_id tie-break).
* ``anomalies_for_backlog``: calibration-PASS **and stable** only (Q2
  ruling: unstable-but-calibrated splits are ranked + flagged but NOT
  pushed — conservative intake surface).
* ``quarantined``: calibration-failing splits with the reason (reask
  discipline lives intake-side).
* honest reports, never silent (RSI2-16): below_minimum cohorts/splits,
  feature exclusions per cohort, and — when ZERO splits pass calibration —
  the §8 homogeneous-corpse verdict object (zero-pass is a VALID outcome,
  not an error).
* ``coverage``: B0-derived coverage % when a B0 coverage summary is
  supplied, else null + the honest b0-pending basis (RSI2-3).

This module WRITES ONLY its own artifact — never factory-consumed config
(hypothesis-generation only).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rsi_v2 import artifacts as A
from rsi_v2 import partitions as P

PROFILE_SCHEMA = "ayumi-rsi-profile-v1"

#: the honest basis while B0 has not classified the wider cell universe.
B0_PENDING_BASIS = "b0-pending: cycle-005 anchor precedent only (8 cells)"


class ProfileError(RuntimeError):
    """Loud profile-assembly violation."""


def split_id(cohort: str, feature_group: str, value: Any, direction: str,
             batch: str) -> str:
    """sha256[:16] of (cohort, feature_group, value, direction, batch_id)."""
    import hashlib
    payload = json.dumps([cohort, feature_group, str(value), direction, batch],
                         sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _per_cell_provenance(split_cells: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per-cell n / n_h1 / n_h2 for a split (computed by mining over the
    split's own rows against each cell's own boundary)."""
    return [
        {"cell": c["cell"], "window": c["window"], "n": c["n"],
         "n_h1": c["n_h1"], "n_h2": c["n_h2"]}
        for c in split_cells
    ]


def write(*, out_dir: Path, batch: str, code_commit: str, tft_dir: Path,
          tft_header: dict[str, Any], config: dict[str, Any],
          mining_out: dict[str, Any], calibration_out: dict[str, Any],
          discovery_units: list[dict[str, Any]],
          registry_record_hashes: dict[str, str],
          b0_coverage: dict[str, Any] | None = None,
          now: datetime | None = None) -> Path:
    """Assemble + write the profile artifact; returns the artifact path.

    ``registry_record_hashes``: cohort -> registry record_sha256 (the
    discovery partition record this batch recorded — provenance closes the
    loop to the shared registry).
    """
    now = now or datetime.now(timezone.utc)

    # cohort-level + per-cell boundaries for provenance recomputation
    cell_boundaries: dict[str, Any] = {}
    cohort_cells: dict[str, list[dict[str, Any]]] = {}
    for unit in discovery_units:
        cohort_cells[unit["cohort"]] = unit["cells"]
        for c in unit["cells"]:
            cell_boundaries[c["cell"]] = P.parse_ts(c["boundary_ts"])

    splits_out: list[dict[str, Any]] = []
    rank_pool: dict[str, dict[str, Any]] = {}
    for s in mining_out["splits"]:
        key = (s["cohort"], s["feature_group"], s["value"], s["direction"])
        cal = calibration_out["results"].get(key)
        if cal is None:
            raise ProfileError(
                f"split {key} has no calibration result — refusing to "
                "publish an uncalibrated split (RSI2-14)")
        sid = split_id(s["cohort"], s["feature_group"], s["value"],
                       s["direction"], batch)
        cells = cohort_cells.get(s["cohort"], [])
        record_hash = registry_record_hashes.get(s["cohort"])
        rec = {
            "split_id": sid,
            "cohort": s["cohort"], "feature_group": s["feature_group"],
            "value": s["value"], "direction": s["direction"],
            "n": s["n"], "n_h1": s["n_h1"], "n_h2": s["n_h2"],
            "mean_r": s["mean_r"], "mean_r_gross": s["mean_r_gross"],
            "median_r": s["median_r"], "effect_r": s["effect_r"],
            "win_rate": s["win_rate"], "mfe_r_median": s["mfe_r_median"],
            "mae_r_median": s["mae_r_median"],
            "h1_h2_flag": s["h1_h2_flag"],
            "h1_mean_r": s["h1_mean_r"], "h2_mean_r": s["h2_mean_r"],
            "t_stat": s["t_stat"],
            "p_raw": cal["p_raw"], "p_exact": cal["p_exact"],
            "p_familywise": cal["p_familywise"],
            "calibration": cal["calibration"],
            "provenance": {
                "cells": _per_cell_provenance(s.get("cells", [])),
                "batch_id": batch,
                "discovery_span_refs": [c["cell"] for c in cells],
                "partition_record_sha256": record_hash,
            },
        }
        splits_out.append(rec)
        if cal["calibration"] == "PASS":
            rank_pool[sid] = rec

    def _rank_key(rec: dict[str, Any]) -> tuple:
        return (0 if rec["h1_h2_flag"] == "stable" else 1,
                -abs(rec["effect_r"]), rec["split_id"])

    ranked_losers = [r["split_id"] for r in sorted(
        (r for r in rank_pool.values() if r["direction"] == "below"),
        key=_rank_key)]
    ranked_survivors = [r["split_id"] for r in sorted(
        (r for r in rank_pool.values() if r["direction"] == "above"),
        key=_rank_key)]

    by_sid = {r["split_id"]: r for r in splits_out}
    anomalies = []
    for sid in set(ranked_losers + ranked_survivors):
        r = by_sid[sid]
        if r["h1_h2_flag"] != "stable":
            continue  # Q2 ruling: unstable-but-calibrated is NOT pushed
        anomalies.append({
            "split_id": sid,
            "tuple": {
                "feature_predicates": [
                    {"feature": r["feature_group"], "op": "==",
                     "value": r["value"]}],
                "direction": "loser" if r["direction"] == "below" else "survivor",
                "population": {"cohort": r["cohort"], "family": r["cohort"],
                               "cohort_mode": config.get("cohort_mode",
                                                         "family-pool")},
            },
            "provenance_ref": sid,
        })
    anomalies.sort(key=lambda a: a["split_id"])

    quarantined = []
    for q in calibration_out["quarantined"]:
        quarantined.append({
            "split_id": split_id(q["cohort"], q["feature_group"], q["value"],
                                 q["direction"], batch),
            "tuple_ref": json.dumps([q["cohort"], q["feature_group"],
                                     str(q["value"]), q["direction"]],
                                    sort_keys=True),
            "reason": q["reason"],
            "batch_id": batch,
        })

    homogeneous_corpse = None
    if not rank_pool:
        # §8: ZERO calibration-passing splits — the honest verdict (valid
        # outcome, not an error), whether nothing was enumerated or nothing
        # survived the correction
        homogeneous_corpse = {
            "verdict": "corpse pile too homogeneous",
            "n_splits_enumerated": len(splits_out),
            "n_passing": 0,
            "pivot_note": "forward-emitted trades",
            "coverage_pct": (b0_coverage or {}).get("coverage_pct"),
        }

    feature_cov = {}
    header_cov = tft_header.get("coverage", {})
    header_excl = tft_header.get("excluded_features", {})
    for cohort in sorted(header_cov):
        feature_cov[cohort] = {
            "excluded": list(header_excl.get(cohort, [])),
            "coverage": {g: header_cov[cohort].get(g)
                         for g in sorted(header_cov[cohort])},
        }

    profile = {
        "schema": PROFILE_SCHEMA,
        "batch_id": batch,
        "created_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "code_commit": code_commit,
        "tft": {
            "dir": str(tft_dir),
            "header_sha256": tft_header.get("header_sha256",
                                            A.sha256_file(Path(tft_dir) / "tft_header.json")),
            "tft_schema": tft_header.get("tft_schema"),
            "built_from_run": tft_header.get("built_from_run"),
            "row_count": tft_header.get("row_count"),
            "cohorts": len(tft_header.get("cells", {})),
            "gate_sources": {c: rec.get("gate_source")
                             for c, rec in sorted(tft_header.get("cells", {}).items())},
        },
        "config": config,
        "coverage": b0_coverage or {
            "coverage_pct": None,
            "basis": B0_PENDING_BASIS,
            "exactly_replayable": None,
            "enumerated": None,
        },
        "feature_coverage_report": feature_cov,
        "discovery_units": discovery_units,
        "splits": splits_out,
        "ranked_losers": ranked_losers,
        "ranked_survivors": ranked_survivors,
        "anomalies_for_backlog": anomalies,
        "quarantined": quarantined,
        "below_minimum": mining_out["below_minimum"],
        "homogeneous_corpse": homogeneous_corpse,
    }

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"profile-{batch}.json"
    A.write_json_atomic(path, profile)
    A.write_checksum_sidecar(path)
    return path


def read_profile(path: Path) -> dict[str, Any]:
    """Verify + load a profile artifact (sidecar + schema)."""
    return A.verify_json_artifact(Path(path), expected_schema=PROFILE_SCHEMA)


def body_digest(profile: dict[str, Any]) -> str:
    """Determinism hash: the body with the header wall-clock normalized
    (created_utc excluded — NFR-1 byte-identity test hashes this)."""
    import hashlib
    import json
    body = {k: v for k, v in profile.items() if k != "created_utc"}
    blob = json.dumps(body, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()
