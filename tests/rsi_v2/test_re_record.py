#!/usr/bin/env python3
"""v2 anchor re-record harness + manifest-v2 validation (card 13068b42
AC2/AC4). Pins:

  * build_manifest_v2 roundtrip  — assembles, intake-validates, and
    self-hashes a v2 manifest whose baseline_cells enumerate all 8 anchor
    cells with tier-consistent declarations; any body tamper breaks the
    self-hash at intake (the v1 contract carried forward);
  * baseline_cells fail-closed  — missing cells, IS cells with tiered
    true, OOS cells with tiered false, missing hashes, and malformed
    declaration shapes are all REFUSED;
  * one-shot guard  — a v2 target manifest refuses re-record; a v1
    target is accepted; a missing target refuses;
  * double-replay determinism gate  — the recorded new evidence is only
    accepted when two independent replays agree bit-exactly on every
    cell (aggregates + trade-set + prefix hashes); any disagreement
    refuses the re-record;
  * end-to-end write path  — run_re_record writes an intake-valid v2
    manifest + checksum sidecar (verify-what-you-wrote), honors dry-run
    (writes nothing), and reports old→new per cell.

Hermetic: synthetic replay reports + synthetic sustained-clean evidence;
the heavy B1 replay is injected, never executed. The cycle ledger is
never touched.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import anchor_regression as AR  # noqa: E402
from rsi_v2 import anchor_set as AS  # noqa: E402
from rsi_v2 import clean_boundary as CB  # noqa: E402
from rsi_v2 import re_record as RR  # noqa: E402
from rsi_v2.artifacts import sha256_file  # noqa: E402

NOW = datetime(2026, 11, 27, 20, 0, 0, tzinfo=timezone.utc)

DECLS_OOS = RR.DEFAULT_OOS_DECLARATIONS
DECLS_IS = RR.DEFAULT_IS_DECLARATIONS


# ---------------------------------------------------------------------------
# synthetic fixtures
# ---------------------------------------------------------------------------
def _boundary_evidence() -> dict:
    """One-symbol sustained-clean evidence that PASSES the shared
    predicate (7 on-schedule M5 closes spanning >= 30 minutes)."""
    readings = []
    for i in range(7):
        minute = i * 5
        readings.append({
            "bar_close_utc": f"2026-11-20T06:{minute:02d}:00+00:00",
            "freshness_seconds": 24.0 + 0.1 * i,
            "observed_at_utc": f"2026-11-20T06:{minute:02d}:24+00:00",
        })
    return {"symbols": {"BTCUSD": {"readings": readings}},
            "observation_method": "synthetic test evidence"}


def _first_record_evidence() -> dict:
    return {"watcher_event_ref": "synthetic-test: watcher event ref",
            "freshness_readings": {"BTCUSD": {"freshness_seconds": 24.0}}}


def _synth_cell(cid: str, n: int, sha: str = "sha-a") -> dict:
    rows_digest = AR.prefix_trades_sha256(
        [{"trade_id": f"t{i:05d}", "entry_ts": "2026-04-01T00:00:00+00:00",
          "outcome_r": -0.4} for i in range(n)], n)
    return {
        "replayed": {"n_trades": n, "expectancy_r": -0.44 + n * 1e-6,
                     "profit_factor": 0.4 + n * 1e-7,
                     "bars_used": 13568 if cid.endswith("@IS") else 13576,
                     "trades_sha256": sha,
                     "prefix_trades_sha256": rows_digest},
        # hash provenance at verdict top level (the unified location the
        # harness reads — legacy IS verdicts carry no hashes inside
        # "replayed"; mirrors anchor_regression.run()'s contract)
        "trades_sha256": sha,
        "prefix_trades_sha256": rows_digest,
        "row_count": n,
        "window_start": "2024-09-06" if cid.endswith("@IS")
        else "2026-04-01",
        "window_end": "2026-03-31" if cid.endswith("@IS")
        else "2026-10-27",
        "verdict": "green"}


def _replay_report(sha: str = "sha-a", mutate: dict | None = None) -> dict:
    cells = {}
    for fam in ("dc-rsi", "kz-adx", "sq-vol", "lbo"):
        cells[f"{fam}@IS"] = _synth_cell(f"{fam}@IS", 100, sha)
        cells[f"{fam}@OOS"] = _synth_cell(f"{fam}@OOS", 60, sha)
    if mutate:
        cid, patch = mutate
        cells[cid]["replayed"] = {**cells[cid]["replayed"], **patch}
    return {"schema": AR.COMPARATOR_SCHEMA, "verdict": "FAIL",
            "cells": cells}


def _v1_manifest(tmp_path: Path) -> Path:
    """A minimal superseded-record file (v1 schema, no baseline_cells —
    the real 2026-11-26 record's shape class)."""
    path = tmp_path / "v2-anchor-set.json"
    path.write_text(json.dumps({
        "schema": AS.MANIFEST_SCHEMA,
        "created_at_utc": "2026-11-26T06:43:49Z",
        "manifest_sha256": "068871cdd2cade78ec9ee91488c41c4ed46cc07b4df703"
                           "ff73d62ce2f64e2c25",
        "boundary_evidence": _boundary_evidence(),
        "first_record_evidence": _first_record_evidence(),
    }, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# sustained-clean fixture sanity (the evidence must genuinely pass)
# ---------------------------------------------------------------------------
def test_fixture_evidence_passes_shared_predicate():
    verdict = CB.evaluate_sustained_clean(_boundary_evidence())
    assert verdict["status"] == "ok", verdict["refused_symbols"]


# ---------------------------------------------------------------------------
# manifest v2 build + intake + self-hash
# ---------------------------------------------------------------------------
def _build_v2_payload():
    cells = RR.build_baseline_cells(_replay_report())
    return AS.build_manifest_v2(
        boundary_evidence=_boundary_evidence(),
        first_record_evidence=_first_record_evidence(),
        baseline_cells=cells,
        re_record_evidence={
            "executed_at_utc": "2026-11-27T20:00:00Z",
            "governance": RR.OWNER_DECISION,
            "run_dir_a": "runs/re-record/x-a",
            "run_dir_b": "runs/re-record/x-b",
            "determinism": "synthetic",
            "supersedes_manifest_sha256": "0" * 64,
            "supersedes_schema": AS.MANIFEST_SCHEMA,
            "replay_report_a_sha256": "a" * 64,
            "replay_report_b_sha256": "b" * 64,
        },
        now=NOW)


def test_manifest_v2_roundtrip_validates_and_self_hashes():
    payload = _build_v2_payload()
    assert payload["schema"] == AS.MANIFEST_SCHEMA_V2
    # intake validation passes, including the self-hash consistency check
    AS.validate_manifest(payload)
    assert payload["manifest_sha256"] == AS.manifest_hash(payload)
    ids = [c["cell_id"] for c in payload["anchor_cells"]]
    assert sorted(ids) == sorted(("dc-rsi@IS", "dc-rsi@OOS", "kz-adx@IS",
                                  "kz-adx@OOS", "sq-vol@IS", "sq-vol@OOS",
                                  "lbo@IS", "lbo@OOS"))
    # IS/OOS tier split pinned on the recorded declarations
    for cid, cell in payload["baseline_cells"].items():
        want = DECLS_IS if cid.endswith("@IS") else DECLS_OOS
        assert cell["declarations"]["tiered"] == want["tiered"]
    # supersession is part of the hashed body (auditability)
    assert payload["re_record_evidence"]["supersedes_manifest_sha256"] \
        == "0" * 64


def test_manifest_v2_tamper_breaks_self_hash_at_intake():
    payload = _build_v2_payload()
    tampered = json.loads(json.dumps(payload))
    tampered["baseline_cells"]["dc-rsi@OOS"]["recorded"]["n_trades"] += 1
    with pytest.raises(AS.AnchorSetError, match="self-hash mismatch"):
        AS.validate_manifest(tampered)


@pytest.mark.parametrize("break_fn,match", [
    (lambda cells: cells.pop("lbo@OOS"), "does not enumerate"),
    (lambda cells: cells["dc-rsi@IS"].__setitem__(
        "declarations", dict(DECLS_OOS)), "IS cells must declare"),
    (lambda cells: cells["dc-rsi@OOS"].__setitem__(
        "declarations", dict(DECLS_IS)), "OOS cells must declare"),
    (lambda cells: cells["kz-adx@OOS"].__setitem__("trades_sha256", ""),
     "non-empty"),
    (lambda cells: cells["kz-adx@OOS"]["recorded"].__setitem__(
        "profit_factor", None), "is missing"),
    (lambda cells: cells["sq-vol@OOS"].__setitem__(
        "declarations", {"tiered": True}), "rejected"),
])
def test_baseline_cells_fail_closed(break_fn, match):
    cells = RR.build_baseline_cells(_replay_report())
    break_fn(cells)
    with pytest.raises(AS.AnchorSetError, match=match):
        AS.build_manifest_v2(
            boundary_evidence=_boundary_evidence(),
            first_record_evidence=_first_record_evidence(),
            baseline_cells=cells,
            re_record_evidence={"executed_at_utc": "x", "governance": "g",
                                "run_dir_a": "a", "run_dir_b": "b",
                                "supersedes_manifest_sha256": "0" * 64},
            now=NOW)


# ---------------------------------------------------------------------------
# one-shot guard + determinism gate
# ---------------------------------------------------------------------------
def test_one_shot_guard_refuses_v2_and_missing(tmp_path):
    payload = _build_v2_payload()
    v2_path = tmp_path / "v2.json"
    v2_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(RR.ReRecordRefused, match="ALREADY v2"):
        RR.load_superseded_record(v2_path)
    with pytest.raises(RR.ReRecordRefused, match="nothing to supersede"):
        RR.load_superseded_record(tmp_path / "absent.json")
    # v1 target is accepted
    v1dir = tmp_path / "v1dir"
    v1dir.mkdir()
    v1 = _v1_manifest(v1dir)
    assert RR.load_superseded_record(v1)["schema"] == AS.MANIFEST_SCHEMA


def test_double_replay_determinism_gate():
    a, b = RR.deterministic_double_replay(
        Path("/tmp/unused"), replay_fn=lambda d: _replay_report())
    assert a is not None and b is not None
    calls = {"n": 0}

    def flaky(_dir):
        calls["n"] += 1
        return _replay_report(mutate=("dc-rsi@OOS", {"n_trades": 61})
                              if calls["n"] == 2 else None)
    with pytest.raises(RR.ReRecordRefused, match="determinism FAILED"):
        RR.deterministic_double_replay(Path("/tmp/unused"),
                                       replay_fn=flaky)


def test_baseline_cells_from_replay_report_shape():
    cells = RR.build_baseline_cells(_replay_report())
    oos = cells["dc-rsi@OOS"]
    assert oos["recorded"]["n_trades"] == 60
    assert oos["window"]["bars_used"] == 13576
    assert oos["trades_sha256"] == "sha-a"
    assert oos["prefix_trades_sha256"]
    assert oos["declarations"] == DECLS_OOS
    assert cells["dc-rsi@IS"]["declarations"] == DECLS_IS


def test_baseline_cells_read_legacy_shaped_is_verdicts():
    """A legacy-dispatched IS verdict (no hashes inside "replayed") must
    still yield baseline_cells via the top-level hash fields — the live
    failure mode of 2026-11-27 ~20:47Z, refused pre-write (one-shot
    guard intact, manifest never written)."""
    report = _replay_report()
    for cell in report["cells"].values():
        cell["replayed"].pop("trades_sha256")
        cell["replayed"].pop("prefix_trades_sha256")
    cells = RR.build_baseline_cells(report)
    assert cells["dc-rsi@IS"]["trades_sha256"] == "sha-a"
    assert cells["dc-rsi@OOS"]["trades_sha256"] == "sha-a"
    # determinism gate sees the same hashes at top level
    a, b = RR.deterministic_double_replay(
        Path("/tmp/unused"), replay_fn=lambda d: report)
    assert a is not None and b is not None


# ---------------------------------------------------------------------------
# end-to-end write path (injected replays; nothing heavy)
# ---------------------------------------------------------------------------
def test_run_re_record_end_to_end_writes_intake_valid_v2(tmp_path):
    v1dir = tmp_path / "current"
    v1dir.mkdir()
    v1 = _v1_manifest(v1dir)
    out = tmp_path / "v2-anchor-set.json"
    summary = RR.run_re_record(
        manifest_out=out, run_dir_base=tmp_path / "rr",
        current_manifest_path=v1,
        replay_fn=lambda d: _replay_report(), now=NOW)
    assert summary["dry_run"] is False
    assert summary["superseded_manifest_sha256"].startswith("068871cd")
    written = json.loads(out.read_text(encoding="utf-8"))
    AS.validate_manifest(written)  # intake-valid, incl. self-hash
    assert written["manifest_sha256"] == summary["manifest_sha256"]
    assert summary["run_dir_a"].endswith("rr-a")
    assert summary["run_dir_b"].endswith("rr-b")
    # checksum sidecar present (sha256sum format), digest = file bytes
    sidecar = Path(str(out) + ".sha256")
    assert sidecar.exists()
    assert sha256_file(out) == sidecar.read_text().split()[0]
    # the tiered gate accepts the recorded baseline against its own
    # replay: record vs replay reproduces GREEN (hash-clean tier)
    rec = written["baseline_cells"]["dc-rsi@OOS"]
    verdict = AR.compare_cell(
        "dc-rsi@OOS",
        {"n_trades": rec["recorded"]["n_trades"],
         "expectancy_r": rec["recorded"]["expectancy_r"],
         "profit_factor": rec["recorded"]["profit_factor"],
         "bars_used": rec["recorded"]["bars_used"],
         "trades_sha256": rec["trades_sha256"],
         "prefix_trades_sha256": rec["prefix_trades_sha256"],
         "declarations": rec["declarations"]},
        {"n_trades": rec["recorded"]["n_trades"],
         "expectancy_r": rec["recorded"]["expectancy_r"],
         "profit_factor": rec["recorded"]["profit_factor"],
         "bars_used": rec["recorded"]["bars_used"],
         "trades_sha256": rec["trades_sha256"],
         "prefix_trades_sha256": rec["prefix_trades_sha256"]})
    assert verdict["tier"] == "hash-clean" and verdict["verdict"] == "green"


def test_run_re_record_dry_run_writes_nothing(tmp_path):
    v1dir = tmp_path / "current"
    v1dir.mkdir()
    v1 = _v1_manifest(v1dir)
    out = tmp_path / "v2-anchor-set.json"
    summary = RR.run_re_record(
        manifest_out=out, run_dir_base=tmp_path / "rr",
        current_manifest_path=v1,
        replay_fn=lambda d: _replay_report(), now=NOW, dry_run=True)
    assert summary["dry_run"] is True
    assert not out.exists()


# ---------------------------------------------------------------------------
# authorized second re-record path (card 600e2823)
# ---------------------------------------------------------------------------
import rsi_cycle_runner_stageb as stageb  # noqa: E402

INSTRUCTION_CARD = "600e2823-03ab-42bd-ad69-c5307cae3e5c"
INSTRUCTION_NOTE = ("owner instruction 2026-12-16: second supersession "
                    "behind the f573b7e9 flip (never hand-pinned)")


def _no_replay(_dir):
    raise AssertionError("replay must not run — refused before any replay")


def _v2_fixture(tmp_path: Path) -> Path:
    path = tmp_path / "v2-anchor-set.json"
    path.write_text(json.dumps(_build_v2_payload()), encoding="utf-8")
    return path


def _flip_geometry_on(monkeypatch):
    """Simulate the f573b7e9 flip (TARGET_FLOOR_ON True) in the live
    module — read fresh by BOTH the recorder and the validator."""
    monkeypatch.setattr(stageb, "TARGET_FLOOR_ON", True)


# AC1: the default path still refuses a v2 target (nothing opened)
def test_default_path_refuses_v2_target_without_instruction(tmp_path,
                                                            monkeypatch):
    v2 = _v2_fixture(tmp_path)
    out = tmp_path / "out.json"
    with pytest.raises(RR.ReRecordRefused, match="ALREADY v2"):
        RR.run_re_record(manifest_out=out, run_dir_base=tmp_path / "rr",
                         current_manifest_path=v2, replay_fn=_no_replay)
    assert not out.exists()
    assert not RR.archive_path_for(v2).exists()
    # half-specified instruction is also refused before any replay
    with pytest.raises(RR.ReRecordRefused, match="REQUIRED TOGETHER"):
        RR.run_re_record(manifest_out=out, run_dir_base=tmp_path / "rr",
                         current_manifest_path=v2, replay_fn=_no_replay,
                         instruction_card=INSTRUCTION_CARD)
    assert not out.exists()


# AC3: malformed UUID / empty note refuse before any replay or write
def test_malformed_instruction_refused_before_any_write(tmp_path):
    v2 = _v2_fixture(tmp_path)
    out = tmp_path / "out.json"
    for card, note in [("not-a-uuid", "note"), (INSTRUCTION_CARD, ""),
                       (INSTRUCTION_CARD, "   "),
                       ("600e2823_03ab_42bd_ad69_c5307cae3e5c", "note"),
                       (INSTRUCTION_CARD.upper(), "note")]:
        with pytest.raises(RR.ReRecordRefused):
            RR.run_re_record(manifest_out=out, run_dir_base=tmp_path / "rr",
                             current_manifest_path=v2, replay_fn=_no_replay,
                             instruction_card=card, instruction_note=note)
    assert not out.exists()
    assert not RR.archive_path_for(v2).exists()
    assert not list(tmp_path.glob("rr-a*")) and not list(tmp_path.glob("rr-b*"))


# AC2: with both arguments the authorized path runs and persists every
# Scope-3 field
def test_authorized_second_re_record_end_to_end(tmp_path, monkeypatch):
    _flip_geometry_on(monkeypatch)
    v2 = _v2_fixture(tmp_path)
    out = tmp_path / "next-anchor-set.json"
    summary = RR.run_re_record(
        manifest_out=out, run_dir_base=tmp_path / "rr",
        current_manifest_path=v2, replay_fn=lambda d: _replay_report(),
        now=NOW, instruction_card=INSTRUCTION_CARD,
        instruction_note=INSTRUCTION_NOTE,
        git_status_fn=lambda _root: None)  # clean-tree injected (AC5 covers dirty)
    written = json.loads(out.read_text(encoding="utf-8"))
    AS.validate_manifest(written)  # intake-valid, incl. the count-2 checks
    sre = written["re_record_evidence"]
    assert sre["supersession_count"] == 2
    assert sre["instruction_card"] == INSTRUCTION_CARD
    assert sre["instruction_note"] == INSTRUCTION_NOTE
    assert sre["supersedes_manifest_sha256"] == \
        _build_v2_payload()["manifest_sha256"]
    assert sre["archive_path"] == str(RR.archive_path_for(v2))
    assert sre["archive_sha256"] == sha256_file(RR.archive_path_for(v2))
    assert re.fullmatch(r"[0-9a-f]{40}", sre["code_commit"])
    assert sre["geometry"] == {"target_floor_on": True, "rr_floor": 1.5,
                               "stop_rule": stageb.STOP_RULE_NAME}
    # archive: byte-identical copy of the superseded record
    archive = RR.archive_path_for(v2)
    assert archive.read_bytes() == v2.read_bytes()
    assert sha256_file(archive) == sre["archive_sha256"]
    assert summary["manifest_sha256"] == written["manifest_sha256"]


# AC4: the archive is exclusive; a second run refuses BEFORE any replay
def test_archive_collision_refuses_before_replay(tmp_path, monkeypatch):
    _flip_geometry_on(monkeypatch)
    v2 = _v2_fixture(tmp_path)
    out = tmp_path / "out.json"
    RR.run_re_record(manifest_out=out, run_dir_base=tmp_path / "rr1",
                     current_manifest_path=v2,
                     replay_fn=lambda d: _replay_report(), now=NOW,
                     instruction_card=INSTRUCTION_CARD,
                     instruction_note=INSTRUCTION_NOTE,
                     git_status_fn=lambda _root: None)
    assert RR.archive_path_for(v2).exists()
    with pytest.raises(RR.ReRecordRefused, match="archive already exists"):
        RR.run_re_record(manifest_out=tmp_path / "out2.json",
                         run_dir_base=tmp_path / "rr2",
                         current_manifest_path=v2, replay_fn=_no_replay,
                         instruction_card=INSTRUCTION_CARD,
                         instruction_note=INSTRUCTION_NOTE)
    assert not (tmp_path / "out2.json").exists()


# AC5: dirty tracked code under scripts/ or src/ refuses before replay
def test_dirty_tracked_code_refused_before_replay(tmp_path, monkeypatch):
    v2 = _v2_fixture(tmp_path)
    out = tmp_path / "out.json"
    for dirty in ("scripts/foo.py", "src/bar.py",
                  "scripts/rsi_v2/anchor_set.py"):
        with pytest.raises(RR.ReRecordRefused, match="dirty"):
            RR.run_re_record(manifest_out=out, run_dir_base=tmp_path / "rr",
                             current_manifest_path=v2, replay_fn=_no_replay,
                             instruction_card=INSTRUCTION_CARD,
                             instruction_note=INSTRUCTION_NOTE,
                             git_status_fn=lambda _root, d=dirty: d)
    assert not out.exists()
    # untracked files do NOT block (the fn reports tracked changes only);
    # geometry flipped ON so the authorized intake accepts the record
    _flip_geometry_on(monkeypatch)
    RR.run_re_record(manifest_out=out, run_dir_base=tmp_path / "rr",
                     current_manifest_path=v2,
                     replay_fn=lambda d: _replay_report(), now=NOW,
                     instruction_card=INSTRUCTION_CARD,
                     instruction_note=INSTRUCTION_NOTE,
                     git_status_fn=lambda _root: None)
    assert out.exists()


# AC6: the validator ENFORCES the supersession fields (naming the field)
# and refuses recorded geometry that differs from live geometry
_BAD_FIELD = {
    "supersession_count": lambda s: s.__setitem__("supersession_count", 3),
    "supersedes_manifest_sha256":
        lambda s: s.__setitem__("supersedes_manifest_sha256", "zz"),
    "instruction_card": lambda s: s.__setitem__("instruction_card", "nope"),
    "instruction_note": lambda s: s.__setitem__("instruction_note", "  "),
    "archive_sha256": lambda s: s.pop("archive_sha256"),
    "archive_path": lambda s: s.__setitem__("archive_path", ""),
    "code_commit": lambda s: s.__setitem__("code_commit", "abc123"),
    "geometry.target_floor_on":
        lambda s: s["geometry"].__setitem__("target_floor_on", False),
    "geometry.rr_floor":
        lambda s: s["geometry"].__setitem__("rr_floor", 1.0),
    "geometry.stop_rule": lambda s: s["geometry"].pop("stop_rule"),
}


@pytest.mark.parametrize("field,break_fn", sorted(_BAD_FIELD.items()))
def test_validator_enforces_supersession_2_fields(field, break_fn):
    payload = _authorized_payload()
    break_fn(payload["re_record_evidence"])
    payload["manifest_sha256"] = AS.manifest_hash(payload)
    with pytest.raises(AS.AnchorSetError, match=field.split(".")[-1]):
        AS.validate_manifest(payload)


def test_validator_refuses_geometry_drift_from_live(tmp_path, monkeypatch):
    payload = _authorized_payload()
    _flip_geometry_on(monkeypatch)
    AS.validate_manifest(payload)  # geometry agrees with live: green
    monkeypatch.setattr(stageb, "TARGET_FLOOR_ON", False)  # live drifted
    with pytest.raises(AS.AnchorSetError, match="differs from the live"):
        AS.validate_manifest(payload)


# count-1 / first-record manifests validate exactly as before
def test_count_1_and_legacy_manifests_validate_as_before():
    legacy = _build_v2_payload()
    assert "supersession_count" not in legacy["re_record_evidence"]
    AS.validate_manifest(legacy)
    count1 = _build_v2_payload()
    count1["re_record_evidence"]["supersession_count"] = 1
    count1["manifest_sha256"] = AS.manifest_hash(count1)
    AS.validate_manifest(count1)
    bad = _build_v2_payload()
    bad["re_record_evidence"]["supersession_count"] = 9
    bad["manifest_sha256"] = AS.manifest_hash(bad)
    with pytest.raises(AS.AnchorSetError, match="supersession_count"):
        AS.validate_manifest(bad)


def _authorized_payload() -> dict:
    """A well-formed supersession-2 manifest body (not yet self-hashed)."""
    payload = _build_v2_payload()
    payload["re_record_evidence"].update({
        "supersession_count": 2,
        "instruction_card": INSTRUCTION_CARD,
        "instruction_note": INSTRUCTION_NOTE,
        "archive_path": "data/rsi/v2-anchor-set.archive-1.json",
        "archive_sha256": "a" * 64,
        "code_commit": "b" * 40,
        "geometry": {"target_floor_on": True, "rr_floor": 1.5,
                     "stop_rule": "clamp(1.5 * ATR14, 10, 30) pips"},
    })
    payload["manifest_sha256"] = AS.manifest_hash(payload)
    return payload
