"""CLI contract for the read-only pre-start ladder replay canary."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys


SCRIPT = Path(__file__).parents[1] / "scripts/ops/ladder_reconcile_canary.py"


def _snapshot() -> dict:
    return {
        "position_id": "synthetic-1", "entry_price": 1.1,
        "risk_dist": 0.001, "side": "long", "original_volume": 1.0,
        "remaining_volume": 1.0, "volume_unit": "lots", "symbol": "EURUSD",
        "rungs_fired": [], "sl_r": None, "carried_pct": 0.0,
        "rung_actions": [], "pending_slice": None, "pending_amend": None,
        "ladder_managed": True, "gate_e2_clean_reads": 2,
    }


def _run(tmp_path: Path, state: dict, capture: dict) -> subprocess.CompletedProcess[str]:
    state_file = tmp_path / "state.json"
    capture_file = tmp_path / "capture.json"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    capture_file.write_text(json.dumps(capture), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--state", str(state_file),
         "--snapshot", str(capture_file), "--label", "synthetic-test"],
        text=True, capture_output=True, check=False,
    )


def test_clean_synthetic_pair_exits_zero(tmp_path: Path):
    result = _run(tmp_path, {"snapshots": [_snapshot()]},
                  {"positions": [{"position_id": "synthetic-1", "volume_lots": 1.0}]})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CANARY PASS" in result.stdout


def test_bad_synthetic_pair_exits_one(tmp_path: Path):
    result = _run(tmp_path, {"snapshots": [_snapshot()]}, {"positions": [{"position_id": "synthetic-1", "volume_lots": 0.0}]})
    assert result.returncode == 1, result.stdout + result.stderr
    assert "CANARY FAIL" in result.stdout


def test_unreadable_input_exits_two(tmp_path: Path):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--state", str(tmp_path / "missing.json"),
         "--snapshot", str(tmp_path / "capture.json")],
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 2
    assert "CANARY ERROR" in result.stdout
