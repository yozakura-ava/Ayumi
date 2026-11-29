"""RSI2-15 integrity unit tests (card 604bc6e7 AC2/AC3): atomic artifacts,
checksums, manifests verified on read, quarantine + halt, completion markers.

Pure unit: tmp_path only, no bar data, no venv dependencies.
"""

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import artifacts as A  # noqa: E402


# ---------------------------------------------------------------------------
# atomic write + verify-on-read
# ---------------------------------------------------------------------------
def test_atomic_write_and_roundtrip(tmp_path):
    p = tmp_path / "cell" / "trades.json"
    sha = A.write_json_atomic(p, {"schema": "x", "n": 3})
    assert p.exists() and sha == A.sha256_file(p)
    payload = A.verify_json_artifact(p, expected_schema="x", expected_sha256=sha)
    assert payload["n"] == 3
    # no temp leftovers (write-temp-then-rename)
    assert not list(p.parent.glob("*.tmp-*"))


def test_tampered_bytes_fail_sidecar(tmp_path):
    p = tmp_path / "a.json"
    A.write_json_atomic(p, {"schema": "x"})
    A.write_checksum_sidecar(p)
    p.write_text('{"schema": "x", "extra": 1}\n')  # mutate after sidecar
    with pytest.raises(A.CorruptionError, match="sidecar checksum mismatch"):
        A.verify_json_artifact(p, expected_schema="x")


def test_manifest_checksum_mismatch_detected(tmp_path):
    p = tmp_path / "a.json"
    sha = A.write_json_atomic(p, {"schema": "x"})
    p.write_text('{"schema": "x", "v": 2}\n')  # tamper, no sidecar
    with pytest.raises(A.CorruptionError, match="manifest checksum mismatch"):
        A.verify_json_artifact(p, expected_schema="x", expected_sha256=sha)


def test_invalid_json_is_corruption(tmp_path):
    p = tmp_path / "a.json"
    p.write_text("{not json")
    with pytest.raises(A.CorruptionError, match="not valid JSON"):
        A.verify_json_artifact(p)


def test_schema_mismatch_is_corruption(tmp_path):
    p = tmp_path / "a.json"
    A.write_json_atomic(p, {"schema": "old_v9"})
    with pytest.raises(A.CorruptionError, match="schema mismatch"):
        A.verify_json_artifact(p, expected_schema="rsi_v2_trades_v1")


def test_missing_artifact_is_corruption(tmp_path):
    with pytest.raises(A.CorruptionError, match="missing"):
        A.verify_json_artifact(tmp_path / "nope.json")


# ---------------------------------------------------------------------------
# run manifest (AC2: every field present and verified on read)
# ---------------------------------------------------------------------------
def _manifest_kwargs():
    return dict(
        run_id="r1", code_commit="dcdb1334deadbeef", container_digest="host-run",
        container_digest_basis="unit test",
        env_fingerprint={"python_version": "3.14", "TZ": "UTC"},
        source_bar_hashes={"frozen_csv": {"M15": {"sha256": "ab" * 32}}},
        seeds={"values": {}}, anchors={"windows": {"IS": ("2024-09-06", "2024-09-10")}},
        schema_versions={"trades": "rsi_v2_trades_v1"},
        b0_gate={"planned": [], "refused": []},
        cells={"lbo@IS": {"status": "run", "trades_sha256": "cd" * 32}},
    )


def test_run_manifest_roundtrip_and_required_fields(tmp_path):
    m = A.build_run_manifest(**_manifest_kwargs())
    assert set(A.RUN_MANIFEST_REQUIRED_FIELDS) <= set(m)
    p = tmp_path / "run_manifest.json"
    A.write_json_atomic(p, m)
    verified = A.verify_run_manifest(p)
    assert verified["run_id"] == "r1"
    assert verified["cells"]["lbo@IS"]["status"] == "run"


def test_run_manifest_missing_field_fails_verification(tmp_path):
    m = A.build_run_manifest(**_manifest_kwargs())
    del m["source_bar_hashes"]
    p = tmp_path / "run_manifest.json"
    A.write_json_atomic(p, m)
    with pytest.raises(A.CorruptionError, match="source_bar_hashes"):
        A.verify_run_manifest(p)


def test_run_manifest_fingerprint_tamper_detected(tmp_path):
    m = A.build_run_manifest(**_manifest_kwargs())
    m["env_fingerprint"]["TZ"] = "America/Toronto"  # mutate WITHOUT re-hashing
    p = tmp_path / "run_manifest.json"
    A.write_json_atomic(p, m)
    with pytest.raises(A.CorruptionError, match="env_fingerprint_sha256"):
        A.verify_run_manifest(p)


def test_run_manifest_cell_record_missing_checksum_fails(tmp_path):
    m = A.build_run_manifest(**_manifest_kwargs())
    m["cells"]["lbo@IS"] = {"status": "run"}  # trades_sha256 dropped
    p = tmp_path / "run_manifest.json"
    A.write_json_atomic(p, m)
    with pytest.raises(A.CorruptionError, match="trades_sha256"):
        A.verify_run_manifest(p)


# ---------------------------------------------------------------------------
# completion markers (AC3)
# ---------------------------------------------------------------------------
def test_complete_marker_roundtrip(tmp_path):
    cell_dir = tmp_path / "cells" / "lbo@IS"
    A.write_complete_marker(cell_dir, "lbo@IS", "trades.json", "ee" * 32,
                            A.TRADES_SCHEMA)
    marker = A.read_complete_marker(cell_dir)
    assert marker["artifact_sha256"] == "ee" * 32
    assert marker["cell_id"] == "lbo@IS"


def test_complete_marker_absent_is_none(tmp_path):
    assert A.read_complete_marker(tmp_path / "cells" / "x@IS") is None


def test_corrupt_complete_marker_raises_not_none(tmp_path):
    cell_dir = tmp_path / "cells" / "x@IS"
    A.write_complete_marker(cell_dir, "x@IS", "trades.json", "ee" * 32, A.TRADES_SCHEMA)
    marker_path = cell_dir / "COMPLETE.json"
    # tamper AFTER the sidecar exists (the realistic corruption: edited bytes)
    payload = json.loads(marker_path.read_text())
    payload["artifact_sha256"] = "ff" * 32
    marker_path.write_text(json.dumps(payload))
    with pytest.raises(A.CorruptionError):
        # corrupt marker is a HALT condition — never silently treated as 'not done'
        A.read_complete_marker(cell_dir)


# ---------------------------------------------------------------------------
# quarantine (AC3: corruption -> quarantine dir + cell halt)
# ---------------------------------------------------------------------------
def test_quarantine_moves_artifacts_and_records_reason(tmp_path):
    cell_dir = tmp_path / "cells" / "dc-rsi@IS"
    cell_dir.mkdir(parents=True)
    (cell_dir / "trades.json").write_text("poison")
    (cell_dir / "trades.json.sha256").write_text("deadbeef  trades.json\n")
    qdir = A.quarantine_cell(tmp_path, "dc-rsi@IS",
                             "manifest checksum mismatch for trades.json",
                             "trades.json")
    assert (qdir / "trades.json").read_text() == "poison"
    reason = json.loads((qdir / "reason.json").read_text())
    assert reason["schema"] == A.QUARANTINE_SCHEMA
    assert reason["cell_id"] == "dc-rsi@IS"
    assert "trades.json" in reason["moved_files"]
    assert not (cell_dir / "trades.json").exists()  # source cell dir emptied


def test_quarantine_of_absent_cell_still_records(tmp_path):
    qdir = A.quarantine_cell(tmp_path, "ghost@OOS", "marker corrupt", None)
    reason = json.loads((qdir / "reason.json").read_text())
    assert reason["moved_files"] == []
