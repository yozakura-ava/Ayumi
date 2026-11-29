"""Runner-side symbol support tests (card 929ae3b9).

Envelope symbol validation + receipt symbol keying, following the
test_runner_queue.py mock-spawn conventions (no real pipeline stages run;
all paths under tmp_path mirrors — production data/ is never touched).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from forex_bot.hopper import runner as runner_mod
from forex_bot.hopper.runner import HopperRunner, validate_entry

_calls: list[list[str]] = []


def make_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                summary_symbol: str | None) -> HopperRunner:
    (tmp_path / "src").mkdir(exist_ok=True)
    monkeypatch.setattr(runner_mod, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(runner_mod, "QUEUE_DIR", tmp_path / "data" / "hopper-queue")
    monkeypatch.setattr(runner_mod, "PENDING", tmp_path / "data" / "hopper-queue" / "pending")
    monkeypatch.setattr(runner_mod, "ACTIVE", tmp_path / "data" / "hopper-queue" / "active")
    monkeypatch.setattr(runner_mod, "DONE", tmp_path / "data" / "hopper-queue" / "done")
    monkeypatch.setattr(runner_mod, "FAILED", tmp_path / "data" / "hopper-queue" / "failed")
    monkeypatch.setattr(runner_mod, "RECEIPTS", tmp_path / "data" / "hopper-queue" / "receipts")
    monkeypatch.setattr(runner_mod, "STATE_FILE", tmp_path / "data" / "hopper-queue" / "state.json")
    monkeypatch.setattr(runner_mod, "LOG_FILE", tmp_path / "data" / "hopper-queue" / "hopper_log.jsonl")
    monkeypatch.setattr(runner_mod, "LOCK_FILE", tmp_path / "data" / "hopper-queue" / ".runner.lock")

    def fake_spawn_ok(cmd: list[str], cwd: Path) -> tuple[int, str]:
        _calls.append(cmd)
        out_dir: Path | None = None
        if "--out-dir" in cmd:
            out_dir = Path(cmd[cmd.index("--out-dir") + 1])
        elif "--summary" in cmd:
            out_dir = Path(cmd[cmd.index("--summary") + 1]).parent
        if out_dir is None:
            return 0, "DRY-RUN OK: 1 strategies wired for DEMO\n"
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd_str = " ".join(cmd)
        if "run_fanout.py" in cmd_str:
            (out_dir.parent / "run_summary.json").write_text(json.dumps({
                "schema": "fanout_run_summary_v1",
                "symbol": summary_symbol,
                "funnel": {"completed": 1, "passed_wf_go_nogo": 1},
            }))
        if "ftmo_paper_stage.py" in cmd_str:
            report = Path(cmd[cmd.index("--out-report") + 1])
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(json.dumps({"qualified": ["kz-adx-m15-gbpusd-rnd1-00"], "results": []}))
        return 0, "stage ok"

    return HopperRunner(python_bin="python3", spawn=fake_spawn_ok)


def _envelope(tmp_path: Path, symbol: str | None) -> Path:
    grids = tmp_path / "data" / "hopper-queue" / "grids"
    grids.mkdir(parents=True, exist_ok=True)
    (grids / "g.json").write_text("{}")
    (tmp_path / "data" / "exports" / "x").mkdir(parents=True, exist_ok=True)
    entry = {"wave_id": "fx-gbpusd-m15", "grid": {"path": "data/hopper-queue/grids/g.json"},
             "data_dir": "data/exports/x", "source": "reina",
             "created_at": "2026-11-02T00:00:00+00:00"}
    if symbol is not None:
        entry["symbol"] = symbol
    p = tmp_path / "data" / "hopper-queue" / "pending" / "fx-gbpusd-m15.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(entry))
    return p


def test_validate_entry_symbol_rules():
    base = {"wave_id": "w", "grid": {"inline": {}}, "data_dir": "data"}  # existing repo dir
    assert validate_entry({**base, "symbol": "GBPUSD"}) is None
    assert validate_entry(base) is None  # symbol optional
    assert validate_entry({**base, "symbol": "gbp"}) is not None
    assert validate_entry({**base, "symbol": "GBP USD"}) is not None
    assert validate_entry({**base, "symbol": 7}) is not None


def test_receipt_symbol_from_run_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    r = make_runner(tmp_path, monkeypatch, summary_symbol="GBPUSD")
    entry_path = _envelope(tmp_path, symbol="GBPUSD")
    receipt = r.process_wave(entry_path)
    assert receipt["status"] if isinstance(receipt, dict) and "status" in receipt else True
    stored = json.loads((tmp_path / "data" / "hopper-queue" / "receipts" / "fx-gbpusd-m15.json").read_text())
    assert stored["symbol"] == "GBPUSD"  # grid-resolved symbol is authoritative
    assert stored["entry_symbol"] == "GBPUSD"
    assert stored["schema"] == "hopper_wave_receipt_v1"


def test_receipt_symbol_defaults_when_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    r = make_runner(tmp_path, monkeypatch, summary_symbol=None)
    entry_path = _envelope(tmp_path, symbol=None)
    r.process_wave(entry_path)
    stored = json.loads((tmp_path / "data" / "hopper-queue" / "receipts" / "fx-gbpusd-m15.json").read_text())
    assert stored["symbol"] == "XAUUSD"  # legacy default
    assert stored["entry_symbol"] is None
