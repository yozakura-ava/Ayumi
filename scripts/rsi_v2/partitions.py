"""Partition derivation + shared partition registry (B2-1, design §4; RSI2-14).

Temporal firewall operationalization for tft_trade_v1 rows:

* **Discovery partition** = the mined TFT itself, per cohort. For each cohort
  the discovery span is the conservative interval
  ``[min(entry_ts), max(exit_ts)]`` over its rows; the H1/H2 boundary is the
  temporal midpoint of the ENTRY range (``first_entry + (last_entry −
  first_entry) / 2``, floored to whole seconds). ``H1 = entry_ts < boundary``,
  ``H2 = entry_ts >= boundary`` — boundary trades fall in H2 (documented,
  deterministic tie-break).
* **Registration partition** is stamped at intake time (backlog_intake), not
  derived from rows.
* **Evaluation windows** are never derived from the mined TFT: they come from
  the caller and must be disjoint from EVERY span recorded in the shared
  registry ("never used in any prior mining, selection, or filter-ranking
  step"). Intake refuses with the overlapping span named (fail-loud).
* **Immutability**: every registry record is content-hashed
  (``record_sha256``); ``verify_registry`` recomputes the hashes so a
  post-intake mutation fails loudly (spec §8 "partition immutability —
  mutation attempt fails").

Evaluation-source policy (orchestrator ruling on card cbb10b9a, Q3):
evaluation partitions may be (a) exactly-replayable B0 cells NOT used in
discovery, or (b) fresh live-emitted trades (B1a). B0-approximate cells may
NEVER serve as evaluation (unprovable disjointness). ``check_evaluation_source``
enforces the vocabulary; ``evaluation_conflicts`` enforces disjointness.

Registry on disk: ``data/rsi/partition_registry.json`` (path configurable),
schema ``ayumi-partition-registry-v1``, append-only records, atomic writes +
checksum sidecars (B1 artifact discipline). Mining writes ONLY this registry
and its own artifacts — never anything the factory consumes.

Reads NOTHING from the TFT but the already-contract-validated rows and the
header's cell records (trades_sha256 / gate_source) — no schema bypass.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REGISTRY_SCHEMA = "ayumi-partition-registry-v1"

#: Evaluation-source vocabulary (Q3 ruling). Anything else — notably
#: ``b0-approximate`` — is refused at intake, loudly.
EVAL_SOURCE_CLASSES = ("b0-exactly-replayable", "live-emitted")


class PartitionError(RuntimeError):
    """Loud partition-registry violation (hash mismatch, overlap, bad source)."""


# ---------------------------------------------------------------------------
# timestamps (ISO strings in rows; parsed here, emitted as ISO strings)
# ---------------------------------------------------------------------------
def parse_ts(value: str) -> datetime:
    """Parse a TFT timestamp (ISO-8601, ``Z`` or explicit offset)."""
    text = value.replace("Z", "+00:00") if isinstance(value, str) else value
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def discovery_boundary(first_entry_ts: str, last_entry_ts: str) -> tuple[datetime, str]:
    """Temporal midpoint of the ENTRY range, floored to whole seconds.

    Returns (boundary_dt, boundary_iso). Spec: halves of the *window*, not
    halves of the trade count — a timestamp midpoint, never median-of-rows.
    """
    a = parse_ts(first_entry_ts)
    b = parse_ts(last_entry_ts)
    if b < a:
        raise PartitionError(
            f"discovery span inverted: first_entry {first_entry_ts} > last_entry "
            f"{last_entry_ts}")
    mid = a + (b - a) / 2
    mid = mid.replace(microsecond=0)  # floor to whole seconds (deterministic)
    return mid, mid.isoformat()


def assign_half(entry_ts: str, boundary: datetime) -> str:
    """H1 = entry < boundary; H2 = entry >= boundary (tie-break: H2)."""
    return "H1" if parse_ts(entry_ts) < boundary else "H2"


# ---------------------------------------------------------------------------
# cohort keying (Q1 ruling: cohort unit is configuration; default family-pool)
# ---------------------------------------------------------------------------
def cohort_key(row: dict[str, Any], mode: str) -> str:
    if mode == "family-pool":
        return row["family"]
    if mode == "cell":
        return row["cell_id"]
    if mode == "symbol":
        return row["symbol"]
    raise PartitionError(f"unknown cohort_mode {mode!r} (family-pool|cell|symbol)")


# ---------------------------------------------------------------------------
# discovery units (per cohort; per-cell records carry their own span halves)
# ---------------------------------------------------------------------------
def discovery_units(rows: list[dict[str, Any]], header: dict[str, Any],
                    cohort_mode: str = "family-pool") -> list[dict[str, Any]]:
    """Derive the discovery units for the mined rows (design §4).

    One unit per cohort: cohort-level span/boundary/halves (used for split
    H1/H2 flags) plus per-cell records (cell, window, span, n, n_h1, n_h2,
    boundary_ts, trades_sha256, gate_source) — recorded, not implied.
    Header cell records are the source for trades_sha256/gate_source; a cell
    absent from the header is a loud error (never an invented provenance).
    """
    header_cells = header.get("cells")
    if not isinstance(header_cells, dict) or not header_cells:
        raise PartitionError("tft header lacks a cells manifest (trades_sha256/gate_source)")

    grouped: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for row in rows:
        grouped.setdefault(cohort_key(row, cohort_mode), {}) \
                .setdefault(row["cell_id"], []).append(row)

    units: list[dict[str, Any]] = []
    for cohort in sorted(grouped):
        cells_out: list[dict[str, Any]] = []
        all_rows: list[dict[str, Any]] = []
        for cell in sorted(grouped[cohort]):
            cell_rows = grouped[cohort][cell]
            rec = header_cells.get(cell)
            if rec is None:
                raise PartitionError(
                    f"cell {cell!r} absent from the tft header cells manifest")
            entries = [parse_ts(r["entry_ts"]) for r in cell_rows]
            exits = [parse_ts(r["exit_ts"]) for r in cell_rows]
            span = (min(entries).isoformat(), max(exits).isoformat())
            b_dt, b_iso = discovery_boundary(min(entries).isoformat(),
                                             max(entries).isoformat())
            n_h1 = sum(1 for r in cell_rows if assign_half(r["entry_ts"], b_dt) == "H1")
            cells_out.append({
                "cell": cell,
                "window": cell_rows[0]["window"],
                "span": [span[0], span[1]],
                "n": len(cell_rows),
                "n_h1": n_h1,
                "n_h2": len(cell_rows) - n_h1,
                "boundary_ts": b_iso,
                "trades_sha256": rec.get("trades_sha256"),
                "gate_source": rec.get("gate_source"),
            })
            all_rows.extend(cell_rows)
        entries_all = [parse_ts(r["entry_ts"]) for r in all_rows]
        exits_all = [parse_ts(r["exit_ts"]) for r in all_rows]
        coh_boundary, coh_boundary_iso = discovery_boundary(
            min(entries_all).isoformat(), max(entries_all).isoformat())
        n_h1 = sum(1 for r in all_rows if assign_half(r["entry_ts"], coh_boundary) == "H1")
        units.append({
            "cohort": cohort,
            "cohort_mode": cohort_mode,
            "n": len(all_rows),
            "span": [min(entries_all).isoformat(), max(exits_all).isoformat()],
            "boundary_ts": coh_boundary_iso,
            "n_h1": n_h1,
            "n_h2": len(all_rows) - n_h1,
            "cells": cells_out,
        })
    return units


# ---------------------------------------------------------------------------
# shared partition registry (append-only, hash-immutability, disjointness)
# ---------------------------------------------------------------------------
def empty_registry() -> dict[str, Any]:
    return {"schema": REGISTRY_SCHEMA, "records": []}


def load_registry(path: Path) -> dict[str, Any]:
    """Load the shared registry; a missing file is an empty registry (the
    first mining batch creates it). A wrong-schema or corrupt file is loud."""
    path = Path(path)
    if not path.exists():
        return empty_registry()
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schema") != REGISTRY_SCHEMA:
        raise PartitionError(
            f"partition registry schema {payload.get('schema')!r} != "
            f"{REGISTRY_SCHEMA!r} — refusing to mine against a foreign registry")
    verify_registry(payload)
    return payload


def _record_body(unit: dict[str, Any], batch_id: str) -> dict[str, Any]:
    return {
        "batch_id": batch_id,
        "cohort": unit["cohort"],
        "cohort_mode": unit.get("cohort_mode", "family-pool"),
        "span": list(unit["span"]),
        "boundary_ts": unit["boundary_ts"],
        "n": unit["n"],
        "cells": unit["cells"],
    }


def _hash_record(body: dict[str, Any]) -> str:
    blob = json.dumps(body, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def record_discovery(registry: dict[str, Any], unit: dict[str, Any],
                     batch_id: str) -> dict[str, Any]:
    """Append ONE immutable discovery record for a cohort unit (in memory).

    Append-only: an identical (batch_id, cohort) record already present is a
    no-op returning the existing record; the same cohort under a DIFFERENT
    batch appends a new record (each batch's mining span is recorded).
    """
    body = _record_body(unit, batch_id)
    digest = _hash_record(body)
    for rec in registry["records"]:
        if rec.get("record_sha256") == digest:
            return rec
    record = dict(body)
    record["record_sha256"] = digest
    registry["records"].append(record)
    return record


def save_registry(registry: dict[str, Any], path: Path) -> str:
    """Persist the registry atomically with a checksum sidecar; returns sha."""
    from rsi_v2.artifacts import write_atomic, write_checksum_sidecar

    verify_registry(registry)
    path = Path(path)
    blob = (json.dumps(registry, indent=2, sort_keys=True) + "\n").encode("utf-8")
    write_atomic(path, blob)
    write_checksum_sidecar(path)
    return hashlib.sha256(blob).hexdigest()


def verify_registry(payload: dict[str, Any]) -> None:
    """Recompute every record hash — a post-intake mutation fails LOUDLY
    (spec §8 partition immutability; the caller quarantines affected
    hypotheses pending re-partitioning)."""
    if payload.get("schema") != REGISTRY_SCHEMA:
        raise PartitionError(
            f"partition registry schema {payload.get('schema')!r} != "
            f"{REGISTRY_SCHEMA!r}")
    for i, rec in enumerate(payload.get("records", [])):
        body = {k: v for k, v in rec.items() if k != "record_sha256"}
        expected = _hash_record(body)
        if rec.get("record_sha256") != expected:
            raise PartitionError(
                f"partition registry record {i} (batch {rec.get('batch_id')!r}, "
                f"cohort {rec.get('cohort')!r}) FAILED its content hash "
                f"(record_sha256={rec.get('record_sha256')!r} != {expected!r}) — "
                "mutation after intake; affected hypotheses must be quarantined "
                "pending re-partitioning")


def all_spans(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Every recorded mining span (cohort-level + per-cell), flat."""
    spans: list[dict[str, Any]] = []
    for rec in payload.get("records", []):
        spans.append({"cohort": rec["cohort"], "cell": None,
                      "start": rec["span"][0], "end": rec["span"][1],
                      "batch_id": rec["batch_id"]})
        for cell_rec in rec.get("cells", []):
            spans.append({"cohort": rec["cohort"], "cell": cell_rec["cell"],
                          "start": cell_rec["span"][0], "end": cell_rec["span"][1],
                          "batch_id": rec["batch_id"]})
    return spans


def evaluation_conflicts(payload: dict[str, Any],
                         window: tuple[str, str]) -> list[dict[str, Any]]:
    """Registry spans intersecting a proposed evaluation window (inclusive
    interval overlap). Intake refuses when the list is non-empty, naming
    every overlapping span (design §9 failure 5)."""
    start, end = parse_ts(window[0]), parse_ts(window[1])
    if end < start:
        raise PartitionError(f"evaluation window inverted: {window}")
    hits = []
    for span in all_spans(payload):
        if parse_ts(span["start"]) <= end and start <= parse_ts(span["end"]):
            hits.append(span)
    return hits


def check_evaluation_source(source_class: str) -> None:
    """Q3 ruling: only exactly-replayable B0 cells and fresh live-emitted
    trades may serve as evaluation partitions — approximate cells NEVER
    (unprovable disjointness)."""
    if source_class not in EVAL_SOURCE_CLASSES:
        raise PartitionError(
            f"evaluation source class {source_class!r} is not admissible "
            f"(allowed: {list(EVAL_SOURCE_CLASSES)}); B0-approximate cells may "
            "never serve as evaluation partitions (orchestrator ruling Q3, "
            "card cbb10b9a)")
