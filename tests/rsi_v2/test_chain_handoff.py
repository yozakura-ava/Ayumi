#!/usr/bin/env python3
"""Chain hand-off action (card ca88b010, DELEG-REF).

Pins the card's acceptance criteria on FIXTURES ONLY — the builder never
runs the rechain action against the live ledger (AC7):

  * AC1 happy path — one anchor-rechained row appended through
    append_row; the next cycle-open takes the new hash as prior (via
    CR.chain_prior_hash) and the gate PASSES on the new manifest;
  * AC2 refusals — each fires BEFORE any write and names its reason:
    chain not exactly one manifest behind; manifest not supersession-2;
    malformed/missing instruction; second hand-off for the same to_hash;
    archive missing / hash mismatch; a CLI --to-hash is IGNORED (the
    to_hash is recomputed from the manifest on disk);
  * AC3 — a manifest changed again after the hand-off still BLOCKS the
    next cycle-open (the amendment-1 gate is untouched and unweakened);
  * AC4 — the appended row passes ledger_migration.classify_line as a
    native row (schema-only classification);
  * AC5 — conditions (c)/(d) are re-evaluated UNDER the lock: an append
    landing between a first check and the write makes the action refuse
    (exactly one winner, the loser refuses loudly);
  * sidecar integrity — a corrupt ledger (checksum mismatch) refuses.

Hermetic: synthetic supersession-2 fixtures (the test_re_record.py
fixture lineage); nothing under the repo's data/ folders is touched.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import rsi_cycle_runner_stageb as stageb  # noqa: E402
from rsi_v2 import anchor_regression as AR  # noqa: E402
from rsi_v2 import anchor_set as AS  # noqa: E402
from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import cycle_runner as CR  # noqa: E402
from rsi_v2 import ledger_migration as LM  # noqa: E402
from rsi_v2 import re_record as RR  # noqa: E402

NOW = datetime(2026, 12, 16, 7, 0, 0, tzinfo=timezone.utc)
OLD_HASH = "8" * 64          # the superseded anchor hash on the fixture chain
INSTRUCTION_CARD = "ca88b010-908a-407a-be0b-961ac462d59f"
INSTRUCTION_NOTE = ("owner instruction 2026-12-16: authorized second "
                    "supersession; move the cycle chain to the new hash")


# ---------------------------------------------------------------------------
# synthetic fixtures (test_re_record.py lineage; heavy replay injected out)
# ---------------------------------------------------------------------------
def _boundary_evidence() -> dict:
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
        "trades_sha256": sha,
        "prefix_trades_sha256": rows_digest,
        "row_count": n,
        "window_start": "2024-09-06" if cid.endswith("@IS")
        else "2026-04-01",
        "window_end": "2026-03-31" if cid.endswith("@IS")
        else "2026-10-27",
        "verdict": "green"}


def _replay_report() -> dict:
    cells = {}
    for fam in ("dc-rsi", "kz-adx", "sq-vol", "lbo"):
        cells[f"{fam}@IS"] = _synth_cell(f"{fam}@IS", 100)
        cells[f"{fam}@OOS"] = _synth_cell(f"{fam}@OOS", 60)
    return {"schema": AR.COMPARATOR_SCHEMA, "verdict": "FAIL",
            "cells": cells}


def _flip_geometry_on(monkeypatch) -> None:
    """Simulate the f573b7e9 flip in the live module (read fresh by the
    supersession-2 validator)."""
    monkeypatch.setattr(stageb, "TARGET_FLOOR_ON", True)


def _supersession2_manifest(tmp_path: Path, monkeypatch,
                            *, supersedes: str = OLD_HASH,
                            archive: Path | None = None,
                            archive_sha: str | None = None,
                            ) -> tuple[Path, str]:
    """A valid authorized supersession-2 manifest fixture (validated by
    the real intake validator). Returns (path, to_hash)."""
    _flip_geometry_on(monkeypatch)
    archive_path = archive or (tmp_path / "v2-anchor-set.archive-1.json")
    if not archive_path.exists():
        archive_path.write_text("{}\n", encoding="utf-8")
    payload = AS.build_manifest_v2(
        boundary_evidence=_boundary_evidence(),
        first_record_evidence=_first_record_evidence(),
        baseline_cells=RR.build_baseline_cells(_replay_report()),
        re_record_evidence={
            "executed_at_utc": "2026-12-16T06:00:00Z",
            "governance": RR.OWNER_DECISION,
            "run_dir_a": "runs/re-record/x-a",
            "run_dir_b": "runs/re-record/x-b",
            "determinism": "synthetic",
            "supersedes_manifest_sha256": supersedes,
            "supersedes_schema": AS.MANIFEST_SCHEMA_V2,
            "replay_report_a_sha256": "a" * 64,
            "replay_report_b_sha256": "b" * 64,
            "supersession_count": 2,
            "instruction_card": INSTRUCTION_CARD,
            "instruction_note": INSTRUCTION_NOTE,
            "archive_path": str(archive_path),
            "archive_sha256": archive_sha or A.sha256_file(archive_path),
            "code_commit": "b" * 40,
            "geometry": {"target_floor_on": True, "rr_floor": 1.5,
                         "stop_rule": stageb.STOP_RULE_NAME},
        },
        now=NOW)
    path = tmp_path / "v2-anchor-set.json"
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    return path, payload["manifest_sha256"]


def _fixture_ledger(tmp_path: Path) -> Path:
    """One executed cycle row whose anchor hash is the superseded one."""
    ledger = tmp_path / "cycle-ledger.jsonl"
    CR.append_row(ledger, {
        "schema": CR.CYCLE_LEDGER_SCHEMA, "kind": CR.KIND_CYCLE,
        "cycle_number": 70, "cycle_id": "fixture", "run_id": "fixture-070",
        "code_commit": "c" * 40,
        "anchor": {"manifest_ref": "data/rsi/v2-anchor-set.json",
                   "manifest_sha256": OLD_HASH},
        "note": "last executed cycle before the authorized supersession",
    })
    return ledger


def _rechain(ledger: Path, manifest: Path, **kw) -> dict:
    return AS.rechain(
        manifest_path=manifest, cycle_ledger_path=ledger,
        instruction_card=kw.pop("instruction_card", INSTRUCTION_CARD),
        instruction_note=kw.pop("instruction_note", INSTRUCTION_NOTE),
        code_commit="d" * 40, now=NOW, **kw)


def _rows(ledger: Path) -> list[dict]:
    return [json.loads(line) for line in
            ledger.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# AC1: happy path — one row; the next cycle-open takes the new hash
# ---------------------------------------------------------------------------
def test_rechain_appends_one_row_and_next_cycle_open_passes(tmp_path,
                                                            monkeypatch):
    manifest, to_hash = _supersession2_manifest(tmp_path, monkeypatch)
    ledger = _fixture_ledger(tmp_path)

    result = _rechain(ledger, manifest)
    assert result["status"] == "ok"
    assert result["to_hash"] == to_hash
    assert result["from_hash"] == OLD_HASH

    rows = _rows(ledger)
    handoffs = [r for r in rows if r.get("kind") == CR.KIND_RECHAIN]
    assert len(handoffs) == 1, "exactly one hand-off row must be appended"
    row = handoffs[0]
    assert row["schema"] == CR.CYCLE_LEDGER_SCHEMA  # native row schema
    assert row["from_hash"] == OLD_HASH and row["to_hash"] == to_hash
    assert row["instruction_card"] == INSTRUCTION_CARD
    assert row["instruction_note"] == INSTRUCTION_NOTE
    assert row["manifest_ref"]
    assert row.get("cycle_number") is None  # consumes NO ordinal
    assert CR.next_cycle_number(rows) == 71  # numbering untouched
    # checksum sidecar consistent (the append went through append_row)
    sidecar = Path(str(ledger) + ".sha256")
    assert sidecar.exists()
    assert sidecar.read_text().split()[0] == A.sha256_file(ledger)

    # the NEXT cycle-open: prior hash from the chain (cycle|rechain), gate
    # PASSES on the new manifest
    prior = CR.chain_prior_hash(_rows(ledger))
    assert prior == to_hash
    manifest_ok, current = AS.gate_cycle_open(manifest, prior)
    assert current == to_hash


def test_chain_prior_hash_prefers_latest_rechain_and_skips_markers(
        tmp_path, monkeypatch):
    """The prior hash is the latest row among cycle|anchor-rechained;
    blocked markers and gate verdicts never contribute."""
    manifest, to_hash = _supersession2_manifest(tmp_path, monkeypatch)
    ledger = _fixture_ledger(tmp_path)
    assert CR.chain_prior_hash(_rows(ledger)) == OLD_HASH
    CR.append_row(ledger, {"schema": CR.CYCLE_LEDGER_SCHEMA,
                           "kind": CR.KIND_BLOCKED, "reason": "loud block"})
    CR.append_row(ledger, {"schema": CR.CYCLE_LEDGER_SCHEMA,
                           "kind": CR.KIND_GATE, "cell_id": "x@OOS"})
    assert CR.chain_prior_hash(_rows(ledger)) == OLD_HASH  # markers skipped
    _rechain(ledger, manifest)
    assert CR.chain_prior_hash(_rows(ledger)) == to_hash
    # cycle_rows still filters to cycle rows only (feed quality, numbering)
    assert len(CR.cycle_rows(_rows(ledger))) == 1


# ---------------------------------------------------------------------------
# AC2: refusals — each BEFORE any write, each naming its reason
# ---------------------------------------------------------------------------
def _assert_untouched(ledger: Path, before: bytes) -> None:
    assert ledger.read_bytes() == before, "a refusal must not write"


def test_refuse_chain_not_exactly_one_behind(tmp_path, monkeypatch):
    manifest, _ = _supersession2_manifest(
        tmp_path, monkeypatch, supersedes="9" * 64)  # wrong superseded hash
    ledger = _fixture_ledger(tmp_path)
    before = ledger.read_bytes()
    with pytest.raises(AS.ChainHandoffRefused, match="not exactly one"):
        _rechain(ledger, manifest)
    _assert_untouched(ledger, before)


def test_refuse_manifest_not_supersession_2(tmp_path, monkeypatch):
    manifest, _ = _supersession2_manifest(tmp_path, monkeypatch)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["re_record_evidence"]["supersession_count"] = 1  # not count 2
    payload["manifest_sha256"] = AS.manifest_hash(payload)
    manifest.write_text(json.dumps(payload, sort_keys=True),
                        encoding="utf-8")
    ledger = _fixture_ledger(tmp_path)
    before = ledger.read_bytes()
    with pytest.raises(AS.ChainHandoffRefused, match="supersession_count"):
        _rechain(ledger, manifest)
    _assert_untouched(ledger, before)


def test_refuse_malformed_instruction(tmp_path, monkeypatch):
    manifest, _ = _supersession2_manifest(tmp_path, monkeypatch)
    ledger = _fixture_ledger(tmp_path)
    before = ledger.read_bytes()
    bad_cards = ["not-a-uuid", INSTRUCTION_CARD.upper(),
                 INSTRUCTION_CARD[:-1]]
    for card in bad_cards:
        with pytest.raises(AS.ChainHandoffRefused, match="instruction_card"):
            _rechain(ledger, manifest, instruction_card=card)
    with pytest.raises(AS.ChainHandoffRefused, match="instruction_note"):
        _rechain(ledger, manifest, instruction_note="   ")
    _assert_untouched(ledger, before)


def test_refuse_second_handoff_for_same_to_hash(tmp_path, monkeypatch):
    manifest, to_hash = _supersession2_manifest(tmp_path, monkeypatch)
    ledger = _fixture_ledger(tmp_path)
    _rechain(ledger, manifest)
    before = ledger.read_bytes()
    with pytest.raises(AS.ChainHandoffRefused, match="already exists"):
        _rechain(ledger, manifest)
    _assert_untouched(ledger, before)


def test_refuse_archive_missing_and_hash_mismatch(tmp_path, monkeypatch):
    archive = tmp_path / "archive.json"
    manifest, _ = _supersession2_manifest(tmp_path, monkeypatch,
                                          archive=archive)
    ledger = _fixture_ledger(tmp_path)
    before = ledger.read_bytes()
    # archive missing
    archive.unlink()  # fixture tmp_path only — never a repo data folder
    with pytest.raises(AS.ChainHandoffRefused, match="archive missing"):
        _rechain(ledger, manifest)
    _assert_untouched(ledger, before)
    # archive hash mismatch
    archive.write_text('{"tampered": true}\n', encoding="utf-8")
    with pytest.raises(AS.ChainHandoffRefused, match="archive hash mismatch"):
        _rechain(ledger, manifest)
    _assert_untouched(ledger, before)


def test_cli_to_hash_is_ignored(tmp_path, monkeypatch):
    """A --to-hash passed on the command line is NEVER trusted: the row's
    to_hash is recomputed from the manifest on disk (condition b)."""
    manifest, real_hash = _supersession2_manifest(tmp_path, monkeypatch)
    ledger = _fixture_ledger(tmp_path)
    result = _rechain(ledger, manifest, cli_to_hash="f" * 64)
    assert result["to_hash"] == real_hash != "f" * 64
    row = [r for r in _rows(ledger)
           if r.get("kind") == CR.KIND_RECHAIN][0]
    assert row["to_hash"] == real_hash


def test_refuse_corrupt_ledger_sidecar(tmp_path, monkeypatch):
    manifest, _ = _supersession2_manifest(tmp_path, monkeypatch)
    ledger = _fixture_ledger(tmp_path)
    sidecar = Path(str(ledger) + ".sha256")
    sidecar.write_text("0" * 64 + "  " + sidecar.name, encoding="utf-8")
    before = ledger.read_bytes()
    with pytest.raises(AS.ChainHandoffRefused, match="sidecar mismatch"):
        _rechain(ledger, manifest)
    _assert_untouched(ledger, before)


# ---------------------------------------------------------------------------
# AC3: a manifest changed again after the hand-off still BLOCKS
# ---------------------------------------------------------------------------
def test_manifest_changed_after_handoff_still_blocks(tmp_path, monkeypatch):
    manifest, to_hash = _supersession2_manifest(tmp_path, monkeypatch)
    ledger = _fixture_ledger(tmp_path)
    _rechain(ledger, manifest)
    prior = CR.chain_prior_hash(_rows(ledger))
    assert prior == to_hash
    # the manifest is changed AGAIN (a valid record, a DIFFERENT hash)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["re_record_evidence"]["instruction_note"] += " (changed)"
    payload["manifest_sha256"] = AS.manifest_hash(payload)
    manifest.write_text(json.dumps(payload, sort_keys=True),
                        encoding="utf-8")
    with pytest.raises(AS.AnchorGateBlocked, match="hash CHANGED"):
        AS.gate_cycle_open(manifest, prior)


# ---------------------------------------------------------------------------
# AC4: native row for ledger_migration.classify_line
# ---------------------------------------------------------------------------
def test_row_classifies_as_native(tmp_path, monkeypatch):
    manifest, _ = _supersession2_manifest(tmp_path, monkeypatch)
    ledger = _fixture_ledger(tmp_path)
    _rechain(ledger, manifest)
    lines = [ln for ln in
             ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    rec, reason = LM.classify_line(lines[-1])
    assert reason is None, f"hand-off row quarantined: {reason}"
    assert rec["kind"] == CR.KIND_RECHAIN


# ---------------------------------------------------------------------------
# AC5: conditions (c)/(d) re-evaluated UNDER the lock
# ---------------------------------------------------------------------------
def _start_thread(fn):
    """Start a worker; the caller joins AFTER releasing any held lock."""
    box: dict = {}

    def run():
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 — relayed below
            box["error"] = exc
    t = threading.Thread(target=run)
    t.start()
    return t, box


def _join(t, box):
    t.join(timeout=30)
    assert not t.is_alive(), "worker thread deadlocked"
    return box.get("result"), box.get("error")


def test_concurrent_duplicate_handoff_refuses_under_lock(tmp_path,
                                                         monkeypatch):
    """Condition (d) is re-evaluated inside the lock: a competing hand-off
    row landing before the write makes the loser refuse — exactly one
    anchor-rechained row for the to_hash, never two."""
    manifest, to_hash = _supersession2_manifest(tmp_path, monkeypatch)
    ledger = _fixture_ledger(tmp_path)
    with CR.ledger_append_lock(ledger):  # hold the lock; the rechain waits
        t, box = _start_thread(lambda: _rechain(ledger, manifest))
        # while the rechain is blocked on the lock, a concurrent winner
        # appends the same to_hash (another process's hand-off)
        CR.append_row(ledger, AS.build_rechain_row(
            from_hash=OLD_HASH, to_hash=to_hash,
            instruction_card=INSTRUCTION_CARD,
            instruction_note="concurrent winner", code_commit="d" * 40,
            manifest_ref="fixture", now=NOW), _locked=True)
    result, error = _join(t, box)
    assert error is not None
    assert "already exists" in str(error), str(error)
    assert result is None
    handoffs = [r for r in _rows(ledger)
                if r.get("kind") == CR.KIND_RECHAIN]
    assert len(handoffs) == 1, "double-append must be impossible"


def test_concurrent_chain_advance_refuses_under_lock(tmp_path, monkeypatch):
    """Condition (c) is re-evaluated inside the lock: a new cycle row
    landing before the write changes the chain hash — the hand-off
    refuses as no longer exactly one manifest behind."""
    manifest, _ = _supersession2_manifest(tmp_path, monkeypatch)
    ledger = _fixture_ledger(tmp_path)
    with CR.ledger_append_lock(ledger):
        t, box = _start_thread(lambda: _rechain(ledger, manifest))
        CR.append_row(ledger, {  # a newer cycle lands first (other process)
            "schema": CR.CYCLE_LEDGER_SCHEMA, "kind": CR.KIND_CYCLE,
            "cycle_number": 71, "cycle_id": "later", "run_id": "fixture-071",
            "code_commit": "c" * 40,
            "anchor": {"manifest_ref": "data/rsi/v2-anchor-set.json",
                       "manifest_sha256": "e" * 64},
        }, _locked=True)
    result, error = _join(t, box)
    assert error is not None
    assert "not exactly one" in str(error), str(error)
    assert result is None
    assert [r for r in _rows(ledger)
            if r.get("kind") == CR.KIND_RECHAIN] == []


def test_append_row_locked_reentry_no_deadlock(tmp_path):
    """The _locked re-entry path appends under a HELD lock (no nested
    flock deadlock) and keeps the sidecar contract."""
    ledger = tmp_path / "ledger.jsonl"
    with CR.ledger_append_lock(ledger):
        sha = CR.append_row(ledger, {"schema": CR.CYCLE_LEDGER_SCHEMA,
                                     "kind": CR.KIND_CYCLE,
                                     "cycle_number": 1}, _locked=True)
    assert Path(str(ledger) + ".sha256").read_text().split()[0] \
        == A.sha256_file(ledger)
    assert sha == A.sha256_file(ledger)
    assert ledger.read_bytes().endswith(b"\n")
