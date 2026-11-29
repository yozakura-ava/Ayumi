"""anchor_set tests (B6-1 m2, card 217e0657) — v2-anchor-set manifest.

Pins: fail-closed intake (missing AND schema-mismatched manifest — round-2
amendment 3 negative ACs), hash-immutability block path (round-3 amendment
1), RSI2-10 enumerated-cell citation as content proof (Yuki condition),
sustained-clean evidence validation at build + intake through the shared
predicate, first-record evidence requirement (round-3 amendment 4,
RSI2-15), governance labeling (round-3 amendment 3), and the orchestrator-
run record action's refusals (overwrite + unproven evidence). All fixtures
are SYNTHETIC — no anchor values ship in this build.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import anchor_set as AS  # noqa: E402
from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import b0_gate as B0  # noqa: E402

NOW = datetime(2026, 3, 3, 10, 0, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _readings():
    base = datetime(2026, 3, 3, 9, 0, 0, tzinfo=timezone.utc)
    return [{"observed_at_utc": _iso(base + timedelta(minutes=5 * i,
                                                      seconds=120)),
             "bar_close_utc": _iso(base + timedelta(minutes=5 * i)),
             "freshness_seconds": 120} for i in range(8)]


def _evidence():
    return {"symbols": {"XAUUSD": {"readings": _readings()}}}


def _first_record():
    return {"watcher_event_ref": "watcher-505b3122:sustained-recovery",
            "freshness_readings": _readings()}


def _review(tmp_path: Path) -> Path:
    review = {"cells": {cid: {"bars": {"window_start": "2024-09-06",
                                       "window_end": "2024-09-10",
                                       "bar_cap": 60000}}
                        for cid in B0.ANCHOR_CELL_IDS}}
    p = tmp_path / "cycle-003-review.json"
    p.write_text(json.dumps(review), encoding="utf-8")
    return p


def _build(tmp_path: Path, *, evidence=None, review=None) -> dict:
    return AS.build_manifest(
        boundary_evidence=evidence if evidence is not None else _evidence(),
        first_record_evidence=_first_record(),
        review_path=review or _review(tmp_path), now=NOW)


# ---------------------------------------------------------------------------
# build + content
# ---------------------------------------------------------------------------
def test_build_manifest_content_proof_and_governance(tmp_path):
    payload = _build(tmp_path)
    assert payload["schema"] == AS.MANIFEST_SCHEMA
    # RSI2-10 enumerated anchor cells, cited with content (not mere existence)
    assert [c["cell_id"] for c in payload["anchor_cells"]] == \
        list(B0.ANCHOR_CELL_IDS)
    assert all(c["window_start"] and c["window_end"] and c["bar_cap"]
               for c in payload["anchor_cells"])
    # round-3 amendment 3 governance labeling
    assert "Program-6" in payload["governance"]["authority"]
    assert "RSI2-10" in payload["governance"]["distinct_from"]
    # shared predicate constants recorded on the manifest
    assert payload["predicate"]["module"] == "rsi_v2.clean_boundary"
    assert payload["predicate"]["max_freshness_seconds"] == 330
    assert payload["predicate"]["sustain_minutes"] == 30
    # boundary evidence embedded + verdict carried
    assert payload["boundary_evidence"] == _evidence()
    assert payload["boundary_verdict"]["status"] == "ok"
    # self-hash consistent
    assert payload["manifest_sha256"] == AS.manifest_hash(payload)


def test_validate_manifest_ok_and_edit_breaks_self_hash(tmp_path):
    payload = _build(tmp_path)
    assert AS.validate_manifest(payload) == payload
    edited = dict(payload)
    edited["created_at_utc"] = "2099-01-01T00:00:00Z"
    with pytest.raises(AS.AnchorSetError, match="self-hash mismatch"):
        AS.validate_manifest(edited)


def test_partial_anchor_citation_refuses(tmp_path):
    review_path = _review(tmp_path)
    review = json.loads(review_path.read_text(encoding="utf-8"))
    del review["cells"]["lbo@OOS"]  # 7 of 8 cited
    review_path.write_text(json.dumps(review), encoding="utf-8")
    with pytest.raises(AS.AnchorSetError, match="lbo@OOS"):
        _build(tmp_path, review=review_path)


def test_build_refuses_evidence_failing_predicate(tmp_path):
    bad = {"symbols": {"XAUUSD": {"readings": _readings()[:2]}}}  # 5min span
    with pytest.raises(AS.AnchorSetError, match="sustained-clean"):
        _build(tmp_path, evidence=bad)


def test_first_record_evidence_required(tmp_path):
    payload = _build(tmp_path)
    payload["first_record_evidence"] = {"watcher_event_ref": None,
                                        "freshness_readings": []}
    with pytest.raises(AS.AnchorSetError, match="first_record_evidence"):
        AS.validate_manifest(payload)


# ---------------------------------------------------------------------------
# fail-closed intake (cycle-open gate)
# ---------------------------------------------------------------------------
def test_missing_manifest_fails_closed(tmp_path):
    with pytest.raises(AS.AnchorGateBlocked, match="fails CLOSED"):
        AS.load_manifest(tmp_path / "absent.json")


def test_foreign_schema_manifest_fails_closed(tmp_path):
    p = tmp_path / "v2-anchor-set.json"
    p.write_text(json.dumps({"schema": "other"}), encoding="utf-8")
    with pytest.raises(AS.AnchorGateBlocked, match="foreign schema"):
        AS.load_manifest(p)


def test_invalid_json_manifest_fails_closed(tmp_path):
    p = tmp_path / "v2-anchor-set.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(AS.AnchorGateBlocked, match="not valid JSON"):
        AS.load_manifest(p)


def test_gate_cycle_open_ok_and_hash_change_blocks(tmp_path):
    manifest_path = tmp_path / "v2-anchor-set.json"
    A.write_json_atomic(manifest_path, _build(tmp_path))
    manifest, sha = AS.gate_cycle_open(manifest_path, prior_hash=None)
    assert sha == manifest["manifest_sha256"]
    # same hash again → ok
    _, sha2 = AS.gate_cycle_open(manifest_path, prior_hash=sha)
    assert sha2 == sha
    # replaced manifest: a DIFFERENT body with valid self-hash → LOUD block
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["boundary_evidence"]["symbols"]["XAUUSD"]["note"] = "tweak"
    payload["manifest_sha256"] = AS.manifest_hash(payload)
    A.write_json_atomic(manifest_path, payload)
    with pytest.raises(AS.AnchorGateBlocked, match="hash CHANGED"):
        AS.gate_cycle_open(manifest_path, prior_hash=sha)


# ---------------------------------------------------------------------------
# orchestrator-run record action (refusals; builder never records)
# ---------------------------------------------------------------------------
def _write_evidence_files(tmp_path: Path, *, clean=True) -> tuple[Path, Path]:
    ev = tmp_path / "evidence.json"
    fre = tmp_path / "first-record.json"
    readings = _readings() if clean else _readings()[:2]
    payload = {"symbols": {"XAUUSD": {"readings": readings}}}
    ev.write_text(json.dumps(payload), encoding="utf-8")
    fre.write_text(json.dumps(_first_record()), encoding="utf-8")
    return ev, fre


def test_record_action_writes_and_verifies(tmp_path, capsys):
    out = tmp_path / "v2-anchor-set.json"
    ev, fre = _write_evidence_files(tmp_path)
    rc = AS.main(["record", "--evidence", str(ev),
                  "--first-record-evidence", str(fre),
                  "--out", str(out), "--review", str(_review(tmp_path))])
    assert rc == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["schema"] == AS.MANIFEST_SCHEMA
    rc = AS.main(["verify", "--manifest", str(out)])
    assert rc == 0
    # overwrite refusal (immutability by construction)
    rc = AS.main(["record", "--evidence", str(ev),
                  "--first-record-evidence", str(fre),
                  "--out", str(out), "--review", str(_review(tmp_path))])
    assert rc == 1
    assert "already exists" in capsys.readouterr().err


def test_record_action_refuses_unproven_evidence(tmp_path, capsys):
    out = tmp_path / "v2-anchor-set.json"
    ev, fre = _write_evidence_files(tmp_path, clean=False)
    rc = AS.main(["record", "--evidence", str(ev),
                  "--first-record-evidence", str(fre),
                  "--out", str(out), "--review", str(_review(tmp_path))])
    assert rc == 1
    assert "sustained-clean" in capsys.readouterr().err
    assert not out.exists()


def test_verify_action_reports_blocked_on_hash_change(tmp_path, capsys):
    manifest_path = tmp_path / "v2-anchor-set.json"
    A.write_json_atomic(manifest_path, _build(tmp_path))
    rc = AS.main(["verify", "--manifest", str(manifest_path),
                  "--prior-hash", "deadbeef"])
    assert rc == 2
    assert "hash CHANGED" in capsys.readouterr().err


def test_default_manifest_path_is_repo_relative():
    assert str(AS.DEFAULT_MANIFEST_PATH) == "data/rsi/v2-anchor-set.json"
