"""Unit tests for the autonomous hopper runner queue/state machine (wave-6).

Heavy pipeline stages (run_fanout, ftmo_paper_stage, optuna, demo wiring) are
MOCKED via HopperRunner.spawn — no real fanouts run here.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

import pytest

from forex_bot.hopper import runner as runner_mod
from forex_bot.hopper.brief_schema import MIN_HYPOTHESES_PER_BATCH
from forex_bot.hopper.runner import (
    HopperRunner,
    ScratchClaimRefusal,
    ScratchQueueRunner,
    validate_entry,
)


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


def make_batch_rows(n: int = 10) -> list[dict]:
    """Validator-conformant hypothesis rows (card aa416d80 fixtures)."""
    return [
        {
            "id": f"hyp-{i:02d}",
            "statement": (
                f"Hypothesis {i:02d}: a mean-reversion edge after a volatility "
                "spike persists into the next session."
            ),
            "source_ref": f"test-ledger.json#hyp-{i:02d}",
            "readout": "retest at t+1; expect positive expectancy",
        }
        for i in range(n)
    ]


def write_scratch_batch(scratch: Path, batch_id: str, rows: list[dict]) -> Path:
    batch = {"schema": "hypothesis_batch", "version": 1, "rows": rows}
    pending = scratch / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    path = pending / f"{batch_id}.json"
    path.write_text(json.dumps(batch), encoding="utf-8")
    return path


def tree_snapshot(root: Path) -> list[tuple[str, int, bytes]]:
    """Full file listing (relative path, size, bytes) for equality checks."""
    if not root.exists():
        return []
    return sorted(
        (str(p.relative_to(root)), p.stat().st_size, p.read_bytes())
        for p in root.rglob("*")
        if p.is_file()
    )


def test_scratch_claim_never_writes_live_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """C1 live-queue guard: with a scratch queue given, the data/hopper-queue
    tree the module would resolve under the repo root is byte-identical."""
    fake_repo = tmp_path / "repo"
    monkeypatch.setattr(runner_mod, "_REPO_ROOT", fake_repo)
    live = fake_repo / "data" / "hopper-queue"
    (live / "pending").mkdir(parents=True)
    (live / "pending" / "live-entry.json").write_text("{}")
    (live / "receipts").mkdir()
    (live / "receipts" / "old.json").write_text("{}")
    before = tree_snapshot(live)
    scratch = tmp_path / "scratch"
    write_scratch_batch(scratch, "scratch-batch", make_batch_rows())
    r = ScratchQueueRunner(queue_dir=scratch, python_bin="python3", spawn=fake_spawn_ok)
    r.claim_batch("scratch-batch")
    assert tree_snapshot(live) == before


def test_claim_batch_happy_path_receipt(tmp_path: Path):
    """C2: a valid 10-row scratch batch is claimed, scored, receipted."""
    scratch = tmp_path / "scratch"
    write_scratch_batch(scratch, "hyp-batch-01", make_batch_rows())
    r = ScratchQueueRunner(queue_dir=scratch, python_bin="python3", spawn=fake_spawn_ok)
    receipt_path = r.claim_batch("hyp-batch-01")
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["batch_id"] == "hyp-batch-01"
    assert receipt["queue_dir"] == str(scratch)
    # parseable UTC finish timestamp
    dt.datetime.fromisoformat(receipt["finished_utc"])
    assert receipt["rows"] == 10
    assert len(receipt["scores"]) == 10
    # claim lifecycle: pending -> active -> done
    assert (scratch / "done" / "hyp-batch-01.json").exists()
    assert not (scratch / "pending" / "hyp-batch-01.json").exists()


def test_claim_next_valid_batch(tmp_path: Path):
    scratch = tmp_path / "scratch"
    write_scratch_batch(scratch, "batch-a", make_batch_rows())
    write_scratch_batch(scratch, "batch-b", make_batch_rows())
    r = ScratchQueueRunner(queue_dir=scratch, python_bin="python3", spawn=fake_spawn_ok)
    receipt_path = r.claim_batch(None)
    assert receipt_path.stem == "batch-a"  # sorted FIFO


def test_claim_missing_batch_refuses(tmp_path: Path):
    """C3a: nonexistent batch id refuses, naming it, with no receipt."""
    scratch = tmp_path / "scratch"
    r = ScratchQueueRunner(queue_dir=scratch, python_bin="python3", spawn=fake_spawn_ok)
    with pytest.raises(ScratchClaimRefusal) as ei:
        r.claim_batch("no-such-batch")
    assert "no-such-batch" in str(ei.value)
    assert not list((scratch / "receipts").glob("*.json"))  # no receipt written


def test_claim_invalid_batch_refuses(tmp_path: Path):
    """C3b: a 9-row batch fails the validator; its reason is surfaced."""
    scratch = tmp_path / "scratch"
    write_scratch_batch(
        scratch, "short-batch", make_batch_rows(MIN_HYPOTHESES_PER_BATCH - 1)
    )
    r = ScratchQueueRunner(queue_dir=scratch, python_bin="python3", spawn=fake_spawn_ok)
    with pytest.raises(ScratchClaimRefusal) as ei:
        r.claim_batch("short-batch")
    assert "below the minimum" in str(ei.value)
    assert not list((scratch / "receipts").glob("*.json"))


def test_cli_claim_batch_end_to_end(tmp_path: Path):
    """C4: scripts/hopper_cli.py claim-batch drives the full scratch path."""
    scratch = tmp_path / "scratch"
    write_scratch_batch(scratch, "cli-batch", make_batch_rows())
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "hopper_cli.py"
    proc = subprocess.run(  # noqa: S603 - fixed internal script path
        [sys.executable, str(script), "claim-batch", "--queue-dir", str(scratch)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "cli-batch" in proc.stdout
    receipts = list((scratch / "receipts").glob("*.json"))
    assert len(receipts) == 1
    assert "cli-batch" in receipts[0].read_text(encoding="utf-8")


def test_cli_claim_missing_batch_nonzero(tmp_path: Path):
    scratch = tmp_path / "scratch"
    (scratch / "pending").mkdir(parents=True)
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "hopper_cli.py"
    proc = subprocess.run(  # noqa: S603 - fixed internal script path
        [
            sys.executable,
            str(script),
            "claim-batch",
            "--queue-dir",
            str(scratch),
            "absent-batch",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode != 0
    assert "absent-batch" in proc.stderr
    assert not list((scratch / "receipts").glob("*.json"))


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
