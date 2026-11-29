"""RSI2-15 artifact integrity: atomic writes, checksums, manifests, quarantine.

Card 604bc6e7 (RSI v2 B1) — AC2 (replay manifest, verified on read) and
AC3 (atomic completion markers; corruption -> quarantine + cell halt;
resumable per-cell partial replay with manifest verification).

Integrity model
---------------
* Every artifact is written ATOMICALLY: bytes land in ``<name>.tmp-<pid>``
  then ``os.replace`` to the final name (write-temp-then-rename). A crash
  mid-write can never leave a truncated final artifact.
* Every artifact carries a sha256 sidecar (``<name>.sha256``) and is
  recorded with its checksum in the run manifest. Readers verify BOTH;
  either mismatch is corruption.
* A cell's completion marker (``COMPLETE.json``) is written only after the
  cell's artifacts verify. Replay resume treats a cell as done iff the
  marker exists AND the recorded checksum matches the artifact bytes AND
  the artifact's internal schema field is the expected one.
* Corruption is never silently skipped: detection moves the poisoned files
  into ``<run>/quarantine/<cell>/`` with a ``reason.json`` and marks the
  cell HALTED in the run report. Halted cells are excluded from the TFT
  (fail-loud, never approximate).

Determinism note (AC6): the per-trade artifact content is a pure function
of (code, bar data, cell config) — no wall-clock, no paths, no snapshot
hashes inside. Those live in the run manifest only, so a re-run of the
same cell reproduces byte-identical artifact bytes while the manifest
honestly records each run's environment.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

#: Schema identifiers (versioned per RSI2-15).
TRADES_SCHEMA = "rsi_v2_trades_v1"
RUN_MANIFEST_SCHEMA = "rsi_v2_run_manifest_v1"
COMPLETE_SCHEMA = "rsi_v2_complete_marker_v1"
QUARANTINE_SCHEMA = "rsi_v2_quarantine_v1"

#: Fields that MUST be present in a run manifest for it to verify (AC2).
#: container_digest may be the honest host marker (recorded, with basis).
RUN_MANIFEST_REQUIRED_FIELDS = (
    "schema",
    "run_id",
    "code_commit",
    "container_digest",
    "container_digest_basis",
    "env_fingerprint",
    "env_fingerprint_sha256",
    "source_bar_hashes",
    "seeds",
    "anchors",
    "schema_versions",
    "b0_gate",
    "cells",
    "generated_at_utc",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_atomic(path: Path, data: bytes) -> None:
    """Write bytes via temp file + os.replace (AC3: write-temp-then-rename)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def write_json_atomic(path: Path, payload: Any, sort_keys: bool = True) -> str:
    """Serialize JSON deterministically, write atomically, return sha256.

    sort_keys=True + json's stable float repr => identical payloads produce
    identical bytes (the determinism property AC6 relies on).
    """
    blob = (json.dumps(payload, indent=2, sort_keys=sort_keys) + "\n").encode("utf-8")
    write_atomic(path, blob)
    return hashlib.sha256(blob).hexdigest()


def write_checksum_sidecar(path: Path) -> str:
    """Write ``<path>.sha256`` (hex digest + filename, sha256sum format)."""
    digest = sha256_file(path)
    write_atomic(Path(str(path) + ".sha256"), f"{digest}  {path.name}\n".encode("utf-8"))
    return digest


class CorruptionError(RuntimeError):
    """Raised when an artifact fails checksum/schema verification."""


def verify_json_artifact(path: Path, expected_schema: str | None = None,
                         expected_sha256: str | None = None) -> Any:
    """Load a JSON artifact, verifying sidecar + manifest checksum + schema.

    Order: file exists -> sidecar matches bytes -> optional manifest checksum
    matches -> optional schema field matches. Any failure raises
    CorruptionError with the exact reason (fail-loud; the caller decides
    quarantine + halt).
    """
    path = Path(path)
    if not path.exists():
        raise CorruptionError(f"artifact missing: {path}")
    actual = sha256_file(path)
    sidecar = Path(str(path) + ".sha256")
    if sidecar.exists():
        recorded = sidecar.read_text(encoding="utf-8").split()[0]
        if recorded != actual:
            raise CorruptionError(
                f"sidecar checksum mismatch for {path.name}: sidecar={recorded} actual={actual}")
    if expected_sha256 is not None and expected_sha256 != actual:
        raise CorruptionError(
            f"manifest checksum mismatch for {path.name}: manifest={expected_sha256} "
            f"actual={actual}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CorruptionError(f"artifact is not valid JSON: {path}: {exc}") from exc
    if expected_schema is not None and payload.get("schema") != expected_schema:
        raise CorruptionError(
            f"schema mismatch for {path.name}: expected={expected_schema} "
            f"actual={payload.get('schema')!r}")
    return payload


# ---------------------------------------------------------------------------
# completion markers (AC3)
# ---------------------------------------------------------------------------
def write_complete_marker(cell_dir: Path, cell_id: str, artifact_name: str,
                          artifact_sha256: str, schema: str) -> None:
    """Write the cell's COMPLETE marker (atomically) after artifacts verify."""
    payload = {
        "schema": COMPLETE_SCHEMA,
        "cell_id": cell_id,
        "artifact": artifact_name,
        "artifact_sha256": artifact_sha256,
        "completed_at_utc": utc_now_iso(),  # marker carries wall clock BY DESIGN:
        # it is a run-bookkeeping record, NOT part of the deterministic
        # per-trade artifact; AC6 byte-identity applies to the trades artifact.
    }
    write_json_atomic(cell_dir / "COMPLETE.json", payload)
    write_checksum_sidecar(cell_dir / "COMPLETE.json")


def read_complete_marker(cell_dir: Path) -> dict | None:
    """Return the verified completion marker, or None when absent.

    CorruptionError propagates: a corrupt marker is a halt condition, not a
    'not done' (the caller quarantines + halts; never silently re-runs).
    """
    path = Path(cell_dir) / "COMPLETE.json"
    if not path.exists():
        return None
    return verify_json_artifact(path, expected_schema=COMPLETE_SCHEMA)


# ---------------------------------------------------------------------------
# quarantine (AC3: corruption -> quarantine dir + that cell halts)
# ---------------------------------------------------------------------------
def quarantine_cell(run_dir: Path, cell_id: str, reason: str,
                    artifact_name: str | None = None) -> Path:
    """Move a cell's poisoned artifacts aside and record why (fail-loud).

    Returns the quarantine dir. The caller MUST mark the cell halted in the
    run report — this function never invents a substitute row.
    """
    cell_dir = Path(run_dir) / "cells" / cell_id
    qdir = Path(run_dir) / "quarantine" / cell_id
    qdir.mkdir(parents=True, exist_ok=True)
    moved: list[str] = []
    if cell_dir.exists():
        for name in sorted(os.listdir(cell_dir)):
            src = cell_dir / name
            if src.is_file():
                shutil.move(str(src), str(qdir / name))
                moved.append(name)
    reason_payload = {
        "schema": QUARANTINE_SCHEMA,
        "cell_id": cell_id,
        "reason": reason,
        "moved_files": moved,
        "artifact_named": artifact_name,
        "quarantined_at_utc": utc_now_iso(),
    }
    write_json_atomic(qdir / "reason.json", reason_payload)
    write_checksum_sidecar(qdir / "reason.json")
    return qdir


# ---------------------------------------------------------------------------
# run manifest (AC2: all fields present and verified on read)
# ---------------------------------------------------------------------------
def build_run_manifest(*, run_id: str, code_commit: str, container_digest: str,
                       container_digest_basis: str, env_fingerprint: dict,
                       source_bar_hashes: dict, seeds: dict, anchors: dict,
                       schema_versions: dict, b0_gate: dict, cells: dict) -> dict:
    """Assemble the RSI2-15 replay manifest with every required field.

    ``env_fingerprint`` is a dict of the environment facts that pin the run;
    ``env_fingerprint_sha256`` is the sha256 of its canonical JSON so the
    fingerprint itself is tamper-evident on read.
    """
    fp_blob = json.dumps(env_fingerprint, sort_keys=True).encode("utf-8")
    manifest = {
        "schema": RUN_MANIFEST_SCHEMA,
        "run_id": run_id,
        "code_commit": code_commit,
        "container_digest": container_digest,
        "container_digest_basis": container_digest_basis,
        "env_fingerprint": env_fingerprint,
        "env_fingerprint_sha256": hashlib.sha256(fp_blob).hexdigest(),
        "source_bar_hashes": source_bar_hashes,
        "seeds": seeds,
        "anchors": anchors,
        "schema_versions": schema_versions,
        "b0_gate": b0_gate,
        "cells": cells,
        "generated_at_utc": utc_now_iso(),
    }
    missing = [f for f in RUN_MANIFEST_REQUIRED_FIELDS if f not in manifest]
    if missing:  # defensive: the field list above is the contract
        raise ValueError(f"run manifest missing required fields: {missing}")
    return manifest


def verify_run_manifest(path: Path) -> dict:
    """Load + verify a run manifest: schema, required fields, fingerprint hash.

    AC2 requires the manifest be *verified on read* — this is that gate.
    """
    payload = verify_json_artifact(path, expected_schema=RUN_MANIFEST_SCHEMA)
    missing = [f for f in RUN_MANIFEST_REQUIRED_FIELDS if f not in payload]
    if missing:
        raise CorruptionError(f"run manifest {path} missing required fields: {missing}")
    fp = payload.get("env_fingerprint")
    fp_blob = json.dumps(fp, sort_keys=True).encode("utf-8")
    if payload.get("env_fingerprint_sha256") != hashlib.sha256(fp_blob).hexdigest():
        raise CorruptionError(f"env_fingerprint_sha256 mismatch in {path}")
    for cell_id, rec in payload.get("cells", {}).items():
        if "status" not in rec:
            raise CorruptionError(
                f"run manifest {path}: cell {cell_id} record missing 'status'")
        # checksums are required only for cells that PRODUCED an artifact;
        # halted cells carry {status, reason} honestly (nothing was written)
        if rec["status"] in ("run", "reused") and "trades_sha256" not in rec:
            raise CorruptionError(
                f"run manifest {path}: cell {cell_id} record missing 'trades_sha256'")
    return payload
