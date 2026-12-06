"""Card 509c9259 (DELEG-REF): RSI v2 dispatcher turns that DIE mid-run must
leave either a complete record or a LOUD, durable partial-state marker —
never silence.

These tests pin the guarantee:
* every cycle turn writes a durable ATTEMPT RECORD before it starts (so a
  hard kill — SIGKILL, host exec abort, gateway restart — still leaves an
  explicit record of the phase the turn reached);
* a CAUGHT failure additionally appends a loud ``cycle-failed`` row to the
  partial-state ledger, naming the phase and the error;
* that row consumes NO cycle ordinal (the durable cycle numbering never
  gains a hole);
* a SUCCESSFUL turn leaves NO partial-state row (no false alarms);
* a dispatcher slot whose artifacts are missing is reported loudly by the
  slot audit — and NOTHING is ever fabricated to fill the hole.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import cycle_attempts as CA  # noqa: E402
from rsi_v2 import cycle_runner as CR  # noqa: E402
from rsi_v2 import contract as C  # noqa: E402

NOW = datetime(2025, 6, 1, 9, 0, 0, tzinfo=timezone.utc)
CYCLE_ID = "2025-06-01"


def _stub_gate(path, prior_hash=None):
    return ({"governance": {"authority": "stub"}}, "stub-anchor-sha")


def _synth_tft(tmp_path: Path, cells: list[str]) -> Path:
    """A minimal valid tft_trade_v1 table dir (header + empty rows file)."""
    tft_dir = tmp_path / "tft"
    tft_dir.mkdir(parents=True, exist_ok=True)
    header = {
        "schema": C.HEADER_SCHEMA, "tft_schema": C.TFT_SCHEMA,
        "coverage": {c: {} for c in cells}, "provenance_notes": {},
        "cells": {c: {"trades_sha256": "sha", "gate_source": "g"}
                  for c in cells},
        "excluded_features": {c: ["spread_percentile"] for c in cells},
    }
    (tft_dir / C.TFT_HEADER_NAME).write_text(
        json.dumps(header, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (tft_dir / C.TFT_ROWS_NAME).write_text("", encoding="utf-8")
    A.write_checksum_sidecar(tft_dir / C.TFT_HEADER_NAME)
    A.write_checksum_sidecar(tft_dir / C.TFT_ROWS_NAME)
    return tft_dir


def _mine_stub(argv: list[str]) -> int:
    """A MINE stub that prints the JSON summary shape mine.py emits."""
    out_dir = Path(argv[argv.index("--out-dir") + 1])
    profile = out_dir / "profile-0001" / "profile.json"
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("{}\n", encoding="utf-8")
    print(json.dumps({
        "batch_id": "batch-fake-0001", "profile": str(profile),
        "splits_enumerated": 12, "calibration_passing": 1,
        "quarantined": 11, "registry": argv[argv.index("--registry") + 1],
        "homogeneous_corpse": False,
    }, sort_keys=True))
    return 0


def _run_cycle(tmp_path, *, mine_fn=None, convert_fn=None,
               cycle_ledger_path=None, cycle_id=CYCLE_ID, now=NOW):
    out_dir = tmp_path / "workspace"
    tft = _synth_tft(tmp_path, ["fam@IS", "fam@OOS"])
    kwargs = dict(
        cycle_id=cycle_id, tft_dir=tft, backlog_dir=tmp_path / "backlog",
        out_dir=out_dir, probe_what="seasonal calendar lens",
        probe_why="LLM prior undersamples calendar regimes",
        cycle_ledger_path=cycle_ledger_path or (tmp_path / "cycle-ledger.jsonl"),
        registry_path=tmp_path / "registry.json",
        conversions_dir=out_dir / "conversions",
        findings_store_path=tmp_path / "findings-v2.jsonl",
        v1_path=tmp_path / "findings-v1.json",
        gate_fn=_stub_gate, now=now, code_commit="c0ffee00")
    if mine_fn is not None:
        kwargs["mine_fn"] = mine_fn
    if convert_fn is not None:
        kwargs["convert_fn"] = convert_fn
    return CR.run_cycle(**kwargs)


def _attempts(tmp_path, ledger=None) -> list[dict]:
    return CA.list_attempt_records(ledger or (tmp_path / "cycle-ledger.jsonl"))


def _partial_rows(tmp_path, ledger=None) -> list[dict]:
    path = CA.partial_ledger_path(ledger or (tmp_path / "cycle-ledger.jsonl"))
    return CA.read_partial_rows(path)


# ---------------------------------------------------------------------------
# the attempt record exists BEFORE any work (the hard-kill guarantee)
# ---------------------------------------------------------------------------
def test_attempt_record_is_written_before_any_cycle_work(tmp_path):
    """A turn that dies in MINE (after the attempt record was written)
    leaves a durable record naming the phase it reached."""
    ledger = tmp_path / "cycle-ledger.jsonl"

    def exploding_mine(argv: list[str]) -> int:
        # the turn dies HERE: mining never finished
        raise RuntimeError("simulated hard death during mining")

    with pytest.raises(RuntimeError, match="simulated hard death"):
        _run_cycle(tmp_path, mine_fn=exploding_mine, cycle_ledger_path=ledger)

    records = _attempts(tmp_path, ledger)
    assert len(records) == 1
    rec = records[0]
    assert rec["status"] == CA.STATUS_FAILED
    assert rec["phase"] == CA.PHASE_MINE
    assert rec["cycle_id"] == CYCLE_ID
    assert rec["error"]["type"] == "RuntimeError"
    assert "simulated hard death" in rec["error"]["message"]
    # the record itself is a durable, verified artifact
    path = Path(rec["path"]) if "path" in rec else None
    assert path is None or path.exists()
    assert CA.read_attempt_record(
        CA.attempt_path(ledger, rec["attempt_id"]))["status"] == \
        CA.STATUS_FAILED


def test_attempt_record_survives_a_hard_kill_without_any_handler(tmp_path):
    """SIGKILL model: the process dies with NO handler running. The record
    written BEFORE the work is the only surviving evidence — and it must be
    discoverable as a STALE (never-completed) attempt."""
    ledger = tmp_path / "cycle-ledger.jsonl"
    attempt = CA.Attempt.open(cycle_ledger_path=ledger, cycle_id=CYCLE_ID,
                              now=NOW)
    attempt.update(CA.PHASE_BASELINE_GATE, now=NOW)
    # ... the process is killed here: nothing else is written.
    later = NOW + timedelta(hours=2)
    stale = CA.stale_attempts(ledger, older_than_seconds=1800, now=later)
    assert [r["attempt_id"] for r in stale] == [attempt.attempt_id]
    assert stale[0]["phase"] == CA.PHASE_BASELINE_GATE


def test_successful_cycle_leaves_no_partial_state_row(tmp_path):
    ledger = tmp_path / "cycle-ledger.jsonl"
    result = _run_cycle(tmp_path, mine_fn=_mine_stub, cycle_ledger_path=ledger)
    assert result["cycle_number"] == 1
    records = _attempts(tmp_path, ledger)
    assert len(records) == 1
    assert records[0]["status"] == CA.STATUS_COMPLETE
    assert records[0]["ledger_row_id"] == result["ledger_row_id"]
    assert records[0]["cycle_number"] == 1
    assert records[0]["intended_cycle_number"] == 1
    assert _partial_rows(tmp_path, ledger) == []  # no false alarm


def test_preflight_refusal_leaves_no_partial_state(tmp_path):
    """An undeclared probe is refused BEFORE any work: nothing started, so
    there is no partial state to record (and no cycle ordinal consumed)."""
    ledger = tmp_path / "cycle-ledger.jsonl"
    out_dir = tmp_path / "workspace"
    tft = _synth_tft(tmp_path, ["fam@IS"])
    with pytest.raises(CR.CycleRunnerError, match="anti-average"):
        CR.run_cycle(
            cycle_id=CYCLE_ID, tft_dir=tft, backlog_dir=tmp_path / "backlog",
            out_dir=out_dir, probe_what="", probe_why="",
            cycle_ledger_path=ledger,
            registry_path=tmp_path / "registry.json",
            conversions_dir=tmp_path / "conversions",
            findings_store_path=tmp_path / "findings-v2.jsonl",
            mine_fn=_mine_stub, gate_fn=_stub_gate, now=NOW)
    assert _partial_rows(tmp_path, ledger) == []
    assert not ledger.exists()  # no cycle row consumed


# ---------------------------------------------------------------------------
# the loud partial-state marker
# ---------------------------------------------------------------------------
def test_caught_failure_appends_loud_partial_state_row(tmp_path):
    ledger = tmp_path / "cycle-ledger.jsonl"

    def exploding_mine(argv: list[str]) -> int:
        raise RuntimeError("boom during mining")

    with pytest.raises(RuntimeError, match="boom during mining"):
        _run_cycle(tmp_path, mine_fn=exploding_mine, cycle_ledger_path=ledger)

    rows = _partial_rows(tmp_path, ledger)
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == CA.KIND_CYCLE_FAILED
    assert row["phase"] == CA.PHASE_MINE
    assert row["error"]["type"] == "RuntimeError"
    assert "boom during mining" in row["reason"]
    assert row["attempt_id"]
    assert Path(row["attempt_ref"]).exists()
    # durable + verified (sidecar present, re-readable)
    path = CA.partial_ledger_path(ledger)
    assert Path(str(path) + ".sha256").exists()
    assert CA.read_partial_rows(path) == rows


def test_partial_state_row_consumes_no_cycle_ordinal(tmp_path):
    """The marker must NOT consume an ordinal: the durable cycle numbering
    never gains a hole and never skips a number."""
    ledger = tmp_path / "cycle-ledger.jsonl"

    def exploding_mine(argv: list[str]) -> int:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        _run_cycle(tmp_path, mine_fn=exploding_mine, cycle_ledger_path=ledger)

    row = _partial_rows(tmp_path, ledger)[0]
    assert row["cycle_number"] is None
    # the attempt record never claims the ordinal was consumed
    rec = _attempts(tmp_path, ledger)[0]
    assert rec["cycle_number"] is None
    assert rec["intended_cycle_number"] == 1
    # the canonical cycle ledger is untouched by the failed turn
    assert not ledger.exists()
    # the NEXT cycle still gets ordinal 1
    result = _run_cycle(tmp_path, mine_fn=_mine_stub, cycle_ledger_path=ledger)
    assert result["cycle_number"] == 1
    rows = CR.read_ledger(ledger)
    assert [r["cycle_number"] for r in CR.cycle_rows(rows)] == [1]


def test_anchor_gate_block_is_a_refusal_not_a_partial_state(tmp_path):
    """The fail-closed anchor gate already appends its own loud
    ``cycle-open-blocked`` marker on the cycle ledger; no partial-state row
    is duplicated for it."""
    ledger = tmp_path / "cycle-ledger.jsonl"
    out_dir = tmp_path / "workspace"
    tft = _synth_tft(tmp_path, ["fam@IS"])

    def blocking_gate(path, prior_hash=None):
        raise CR.AS.AnchorGateBlocked("manifest missing")

    with pytest.raises(CR.AS.AnchorGateBlocked):
        CR.run_cycle(
            cycle_id=CYCLE_ID, tft_dir=tft, backlog_dir=tmp_path / "backlog",
            out_dir=out_dir, probe_what="w", probe_why="w",
            cycle_ledger_path=ledger,
            registry_path=tmp_path / "registry.json",
            conversions_dir=tmp_path / "conversions",
            findings_store_path=tmp_path / "findings-v2.jsonl",
            mine_fn=_mine_stub, gate_fn=blocking_gate, now=NOW)
    assert _partial_rows(tmp_path, ledger) == []
    kinds = [r.get("kind") for r in CR.read_ledger(ledger)]
    assert CR.KIND_BLOCKED in kinds
    records = _attempts(tmp_path, ledger)
    assert records[0]["status"] == CA.STATUS_BLOCKED


# ---------------------------------------------------------------------------
# the dispatcher slot audit
# ---------------------------------------------------------------------------
def test_expected_slots_follows_the_dispatcher_cron_grid():
    now = datetime(2025, 6, 2, 9, 0, 0, tzinfo=timezone.utc)
    slots = CA.expected_slots(now=now, lookback=3, grace_minutes=180)
    # The cron grid is 41 */6 * * * UTC => 00:41Z / 06:41Z / 12:41Z / 18:41Z.
    # The 2025-06-02 06:41Z slot is only 139 minutes old at 09:00Z, i.e.
    # INSIDE the 180-minute grace window: a slot that may still be running
    # is never audited. The most recent auditable slot is 2025-06-02 00:41Z.
    assert [s.strftime("%Y-%m-%dT%H%MZ") for s in slots] == [
        "2025-06-02T0041Z", "2025-06-01T1841Z", "2025-06-01T1241Z"]


def test_slot_audit_reports_a_missing_slot_loudly_and_fabricates_nothing(
        tmp_path):
    ledger = tmp_path / "cycle-ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("", encoding="utf-8")
    spot_dir = tmp_path / "spot-checks"
    spot_dir.mkdir()
    slot = datetime(2025, 6, 1, 12, 41, 0, tzinfo=timezone.utc)

    report = CA.audit_slots(cycle_ledger_path=ledger, spot_check_dir=spot_dir,
                            slots=[slot], now=NOW)

    assert report["incomplete"] == ["2025-06-01T1241Z"]
    entry = report["slots"][0]
    assert entry["marked"] is True
    assert "cycle ledger row" in entry["missing"]
    assert "spot-check artifact" in entry["missing"]
    # NOTHING was fabricated: no spot-check file, no cycle row
    assert list(spot_dir.iterdir()) == []
    assert CR.read_ledger(ledger) == []
    # but the failure is LOUD: a durable partial-state row exists
    rows = _partial_rows(tmp_path, ledger)
    assert len(rows) == 1
    assert rows[0]["kind"] == CA.KIND_SLOT_INCOMPLETE
    assert rows[0]["cycle_number"] is None
    assert "2025-06-01T1241Z" in rows[0]["reason"]


def test_slot_audit_is_idempotent(tmp_path):
    ledger = tmp_path / "cycle-ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("", encoding="utf-8")
    spot_dir = tmp_path / "spot-checks"
    spot_dir.mkdir()
    slot = datetime(2025, 6, 1, 12, 41, 0, tzinfo=timezone.utc)
    CA.audit_slots(cycle_ledger_path=ledger, spot_check_dir=spot_dir,
                   slots=[slot], now=NOW)
    second = CA.audit_slots(cycle_ledger_path=ledger, spot_check_dir=spot_dir,
                             slots=[slot], now=NOW)
    assert second["marked"] == []  # already marked
    assert len(_partial_rows(tmp_path, ledger)) == 1


def test_slot_audit_accepts_a_complete_slot(tmp_path):
    """A slot with a cycle row, its scorecard AND its spot-check is
    complete: no marker, no false alarm."""
    ledger = tmp_path / "cycle-ledger.jsonl"
    spot_dir = tmp_path / "spot-checks"
    spot_dir.mkdir()
    scorecard = tmp_path / "workspace" / "runs" / "r1" / "scorecard.json"
    scorecard.parent.mkdir(parents=True)
    scorecard.write_text(json.dumps({"schema": "x", "scorecard_id": "y"}),
                         encoding="utf-8")
    slot = datetime(2025, 6, 1, 12, 41, 0, tzinfo=timezone.utc)
    row = {
        "schema": CR.CYCLE_LEDGER_SCHEMA, "kind": CR.KIND_CYCLE,
        "cycle_number": 1, "cycle_id": CYCLE_ID,
        "started_at_utc": "2025-06-01T12:41:30Z",
        "completed_at_utc": "2025-06-01T12:55:00Z",
        "scorecard": {"id": "y", "ref": "r", "sha256": "s",
                      "path": str(scorecard)},
    }
    ledger.write_text(json.dumps(row) + "\n", encoding="utf-8")
    (spot_dir / "spot-check-2025-06-01-1241.json").write_text(
        json.dumps({"ok": True}), encoding="utf-8")

    report = CA.audit_slots(cycle_ledger_path=ledger, spot_check_dir=spot_dir,
                            slots=[slot], now=NOW)
    assert report["incomplete"] == []
    assert report["slots"][0]["complete"] is True
    assert _partial_rows(tmp_path, ledger) == []


def test_a_running_slot_is_never_reported_as_dead(tmp_path):
    """The grace window keeps a possibly-still-running slot out of the
    audit — a live turn is never called dead."""
    now = datetime(2025, 6, 1, 13, 0, 0, tzinfo=timezone.utc)
    slots = CA.expected_slots(now=now, lookback=2, grace_minutes=180)
    assert all(s < now - timedelta(minutes=180) for s in slots)
