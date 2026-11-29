"""Tests for run_fanout per-trial row emission (council R2, card 3d75cfd8)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "factory"
sys.path.insert(0, str(SCRIPTS))

import run_fanout  # noqa: E402


def test_trial_row_completed():
    art = {
        "schema": "fanout_candidate_v1",
        "sprint": "sprint-x",
        "candidate_id": "c1",
        "family": "f",
        "timeframe": "M15",
        "params": {"a": 1},
        "status": "completed",
        "git_tip": "tip",
        "run_config_md5": "md5",
        "walk_forward": {
            "go_nogo": True,
            "aggregated": {"mean_sharpe": 1.0},
            "windows": [{"idx": 0, "trades": 10}, {"idx": 1, "trades": 5}],
        },
        "confidence_scores": {"n_signals_scored": 42},
    }
    row = run_fanout._trial_row_from_artifact(art)
    assert row["schema"] == "fanout_trial_row_v1"
    assert row["cell"] == "f:M15"
    assert row["n_trades"] == 15
    assert row["go_nogo"] is True
    assert row["n_signals"] == 42
    assert row["windows"] == art["walk_forward"]["windows"]


def test_trial_row_skipped_admission_has_no_window_series():
    art = {
        "candidate_id": "c2",
        "family": "f",
        "timeframe": "H1",
        "status": "skipped_admission",
    }
    row = run_fanout._trial_row_from_artifact(art)
    assert row["n_trades"] is None
    assert row["windows"] is None
    assert row["status"] == "skipped_admission"


def test_append_trial_row_jsonl(tmp_path):
    p = tmp_path / "trials.jsonl"
    run_fanout._append_trial_row(
        p, {"candidate_id": "x", "family": "f", "timeframe": "M5", "status": "error"}
    )
    run_fanout._append_trial_row(p, {"family": "f"})  # no candidate_id -> ignored
    rows = [json.loads(line) for line in p.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["candidate_id"] == "x"
    assert rows[0]["status"] == "error"
