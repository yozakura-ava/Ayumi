"""Unit tests for the autonomous hopper runner queue/state machine (wave-6).

Heavy pipeline stages (run_fanout, ftmo_paper_stage, optuna, demo wiring) are
MOCKED via HopperRunner.spawn — no real fanouts run here.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from forex_bot.hopper import runner as runner_mod
from forex_bot.hopper.runner import HopperRunner, validate_entry


def make_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HopperRunner:
    """Runner rooted at a tmp repo mirror (data/hopper-queue only)."""
    (tmp_path / "src").mkdir(exist_ok=True)
    monkeypatch.setattr(runner_mod, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(runner_mod, "QUEUE_DIR", tmp_path / "data" / "hopper-queue")
    monkeypatch.setattr(runner_mod, "PENDING", tmp_path / "data" / "hopper-queue" / "pending")
    monkeypatch.setattr(runner_mod, "ACTIVE", tmp_path / "data" / "hopper-queue" / "active")
    monkeypatch.setattr(runner_mod, "DONE", tmp_path / "data" / "hopper-queue" / "done")
    monkeypatch.setattr(runner_mod, "FAILED", tmp_path / "data" / "hopper-queue" / "failed")
    monkeypatch.setattr(
        runner_mod, "RECEIPTS", tmp_path / "data" / "hopper-queue" / "receipts"
    )
    monkeypatch.setattr(
        runner_mod, "STATE_FILE", tmp_path / "data" / "hopper-queue" / "state.json"
    )
    monkeypatch.setattr(
        runner_mod, "LOG_FILE", tmp_path / "data" / "hopper-queue" / "hopper_log.jsonl"
    )
    monkeypatch.setattr(
        runner_mod, "LOCK_FILE", tmp_path / "data" / "hopper-queue" / ".runner.lock"
    )
    # Card 3cc6e06e: fixture env pretends the runner HAS demo creds so
    # these tests keep the 4-stage (dry-run included) path.
    monkeypatch.setenv(runner_mod.DEMO_CLIENT_ID_ENV, "test-client-id")
    monkeypatch.setenv(runner_mod.DEMO_CLIENT_SECRET_ENV, "test-client-secret")
    return HopperRunner(python_bin="python3", spawn=fake_spawn_ok)


_calls: list[list[str]] = []


def fake_spawn_ok(cmd: list[str], cwd: Path) -> tuple[int, str]:
    """Fake heavy stages: fabricate the artifacts each stage expects."""
    _calls.append(cmd)
    out_dir: Path | None = None
    if "--out-dir" in cmd:
        out_dir = Path(cmd[cmd.index("--out-dir") + 1])
    elif "--summary" in cmd:
        out_dir = Path(cmd[cmd.index("--summary") + 1]).parent
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
    cmd_str = " ".join(cmd)
    if out_dir is None:
        return 0, "DRY-RUN OK: 1 strategies wired for DEMO\n"
    if "run_fanout.py" in cmd_str:
        # real run_fanout writes the summary at out_dir/../run_summary.json
        (out_dir.parent / "run_summary.json").write_text(json.dumps({
            "schema": "fanout_run_summary_v1",
            "funnel": {"completed": 3, "passed_wf_go_nogo": 1},
        }))
        return 0, "fanout ok\n"
    if "ftmo_paper_stage.py" in cmd_str:
        (out_dir / "ftmo_staging.json").write_text(json.dumps({
            "schema": "ftmo_paper_staging_v1", "qualified": ["cand-a"],
        }))
        return 0, "staged\n"
    if "optuna_walkforward.py" in cmd_str:
        return 0, "wave-4 Optuna pass: 1 candidates\n"
    if "run_wave5_paper_demo" in cmd_str:
        return 0, "DRY-RUN OK: 1 strategies wired for DEMO\n"
    return 0, "ok\n"


def fake_spawn_fail(cmd: list[str], cwd: Path) -> tuple[int, str]:
    _calls.append(cmd)
    return 2, "FATAL: boom\n"


def drop_entry(name: str, **over) -> Path:
    grids = runner_mod._REPO_ROOT / "grids"
    grids.mkdir(parents=True, exist_ok=True)
    (grids / "g.json").write_text("{}")
    (runner_mod._REPO_ROOT / "data").mkdir(exist_ok=True)
    entry = {
        "wave_id": name,
        "grid": {"path": "grids/g.json"},
        "data_dir": "data",
        "priority": 100,
        "source": "test",
        "created_at": "2026-11-02T00:00:00+00:00",
    }
    entry.update(over)
    p = runner_mod.PENDING / f"{name}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(entry))
    return p


@pytest.fixture(autouse=True)
def _reset_calls():
    _calls.clear()
    yield


def test_priority_then_fifo_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    r = make_runner(tmp_path, monkeypatch)
    drop_entry("b-late", priority=50, created_at="2026-11-02T10:00:00+00:00")
    drop_entry("a-early", priority=50, created_at="2026-11-02T09:00:00+00:00")
    drop_entry("c-low", priority=200)
    order = [p.stem for p in r._entries()]
    loaded = [e["wave_id"] for e in r._load_entries()]
    assert loaded == ["a-early", "b-late", "c-low"]
    assert r._next_entry().name.startswith("a-early")
    assert isinstance(order, list)


def test_validate_entry_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    make_runner(tmp_path, monkeypatch)
    (runner_mod._REPO_ROOT / "grids").mkdir(parents=True, exist_ok=True)
    (runner_mod._REPO_ROOT / "grids" / "g.json").write_text("{}")
    assert validate_entry({"wave_id": "x", "grid": {"path": "grids/g.json"},
                           "data_dir": "data"}) is None
    assert validate_entry({"wave_id": "x", "grid": {}, "data_dir": "data"}) is not None
    assert validate_entry({"wave_id": "x y", "grid": {"path": "grids/g.json"},
                           "data_dir": "data"}) is not None
    assert validate_entry({"wave_id": "x", "grid": {"path": "nope.json"},
                           "data_dir": "data"}) is not None


def test_wave_success_receipt_and_moves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    r = make_runner(tmp_path, monkeypatch)
    p = drop_entry("w1")
    receipt = r.process_wave(p)
    assert receipt["wave_id"] == "w1"
    assert receipt["gates"]["ftmo_qualified"] == 1
    assert receipt["gates"]["candidates_completed"] == 3
    assert (runner_mod.DONE / "w1.json").exists()
    assert not p.exists()
    assert (runner_mod.RECEIPTS / "w1.json").exists()
    assert len(_calls) == 4  # fanout, ftmo, optuna (1 qualifier), demo
    state = json.loads(runner_mod.STATE_FILE.read_text())
    assert state["current_wave"] is None
    log = (tmp_path / "data" / "hopper-queue" / "hopper_log.jsonl").read_text()
    assert "wave_claimed" in log and "wave_done" in log


def test_stage_failure_moves_to_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    make_runner(tmp_path, monkeypatch)
    r = HopperRunner(python_bin="python3", spawn=fake_spawn_fail)
    p = drop_entry("w2")
    res = r.process_wave(p)
    assert res["status"] == "failed"
    failed = json.loads((runner_mod.FAILED / "w2.json").read_text())
    assert "stage fanout failed" in failed["error"]
    assert json.loads(runner_mod.STATE_FILE.read_text())["current_wave"] is None


def test_blocked_by_data_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    make_runner(tmp_path, monkeypatch)
    r = make_runner(tmp_path, monkeypatch)
    p = drop_entry("w3", blocked_by_data="missing XAUUSD_H1_full.csv export")
    res = r.process_wave(p)
    assert res["status"] == "failed"
    failed = json.loads((runner_mod.FAILED / "w3.json").read_text())
    assert "blocked-by-data" in failed["error"]
    assert _calls == []  # no stages ran


def test_resume_reuses_out_dir_and_skips_done_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    r = make_runner(tmp_path, monkeypatch)
    p = drop_entry("w4")
    r.process_wave(p)
    first_out = json.loads((runner_mod.RECEIPTS / "w4.json").read_text())["out_dir"]

    # simulate interruption mid-wave: put entry back in active/ + state wave
    done_file = runner_mod.DONE / "w4.json"
    done_file.rename(runner_mod.ACTIVE / "w4.json")
    state = json.loads(runner_mod.STATE_FILE.read_text())
    state["current_wave"] = {"wave_id": "w4", "out_dir": first_out,
                             "stages_completed": ["fanout", "ftmo_stage"]}
    STATE_FILE = runner_mod.STATE_FILE
    STATE_FILE.write_text(json.dumps(state))

    r2 = make_runner(tmp_path, monkeypatch)
    receipt = r2.resume_interrupted()
    assert receipt["wave_id"] == "w4"
    assert json.loads((runner_mod.RECEIPTS / "w4.json").read_text())["out_dir"] == first_out
    # all 4 stage markers already present from the first pass -> nothing re-ran
    assert len(_calls) == 4
    assert (runner_mod.DONE / "w4.json").exists()


def test_status_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    make_runner(tmp_path, monkeypatch)
    r = make_runner(tmp_path, monkeypatch)
    drop_entry("s1")
    st = r.status()
    assert st["queue_depth"] == 1
    assert st["pending"] == ["s1"]
    assert st["active"] is None
    assert st["last_receipt"] is None
    r.process_wave(runner_mod.PENDING / "s1.json")
    st2 = r.status()
    assert st2["queue_depth"] == 0
    assert st2["done_count"] == 1
    assert st2["last_receipt"]["wave_id"] == "s1"
    assert st2["recent_log"]


def test_inline_grid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    make_runner(tmp_path, monkeypatch)
    r = make_runner(tmp_path, monkeypatch)
    p = runner_mod.PENDING / "w5.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "wave_id": "w5", "grid": {"inline": {"version": "x", "candidates": []}},
        "data_dir": "data",
    }))
    receipt = r.process_wave(p)
    assert receipt["wave_id"] == "w5"
    out_dir = Path(receipt["out_dir"])
    assert (out_dir / "grid_inline.json").exists()
    assert (runner_mod.DONE / "w5.json").exists()
