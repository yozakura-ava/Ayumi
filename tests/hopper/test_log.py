"""Tests for the append-only hopper audit log."""

from forex_bot.hopper.log import HopperLog


def test_append_and_read_roundtrip(tmp_path):
    log = HopperLog(tmp_path / "hopper_log.jsonl")
    log.append("emitted", {"brief_uuid": "u1", "generator": "G2"})
    log.append("scored", {"brief_uuid": "u1", "band": "human_gate"})
    rows = log.rows()
    assert len(rows) == 2
    assert rows[0]["event"] == "emitted"
    assert "ts" in rows[0]


def test_unexplained_transition_flagged(tmp_path):
    log = HopperLog(tmp_path / "hopper_log.jsonl")
    log.append("emitted", {"brief_uuid": "u1", "band": "rescore_or_kill"})
    log.append("manual_move", {"brief_uuid": "u1", "band": "auto_promote"})
    problems = log.verify_no_unexplained_transitions()
    assert len(problems) == 1
    assert "u1" in problems[0]


def test_scored_transitions_explained(tmp_path):
    log = HopperLog(tmp_path / "hopper_log.jsonl")
    log.append("emitted", {"brief_uuid": "u1", "band": "rescore_or_kill"})
    log.append("scored", {"brief_uuid": "u1", "band": "auto_promote"})
    assert log.verify_no_unexplained_transitions() == []
