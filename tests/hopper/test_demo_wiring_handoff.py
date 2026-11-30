"""Demo-wiring deploy handoff tests (card 6ecccc48).

Covers the hopper demo_wiring stage's optional deploy handoff to the C3
systemd unit (ayumi-demo-roster.service):

  AC1  qualified>0 + operator switch armed + dry-run pass -> handoff via
       ``systemctl --user restart ayumi-demo-roster.service`` (subprocess
       MOCKED — never a real unit, never a real session); the receipt
       records the deployed set (qualified ids, staged config path,
       systemctl exit, resulting unit state).
  AC2  qualified=0 -> dry-run only; receipt/stage-note shape unchanged
       (no ``demo_deploy`` key, no systemctl call).
  AC3  switch DEFAULT OFF -> current behavior (no systemctl call even
       with qualifiers).
  AC4  no real session and no real systemctl anywhere: subprocess.run is
       mocked and the demo stage command itself keeps ``--dry-run``.
  AC5  fail-closed demo guard: any live-host signal (staged config or
       C3 roster config pinning a non-demo openapi_host, or a non-paper
       account mode) -> loud refusal, no restart, refusal recorded.

Handoff failures (systemctl non-zero exit / timeout) are ledgered
outcomes, not wave failures — the dry-run gate already passed.
"""

from __future__ import annotations

import json
import subprocess
import types
from pathlib import Path

import pytest
import yaml

from forex_bot.hopper import runner as runner_mod
from forex_bot.hopper.runner import HopperRunner

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)

# Mutable per-test knobs consumed by the fake stage spawn.
FAKE: dict = {
    "qualified": ["cand-a"],
    "staged_text": yaml.safe_dump({
        "account": {"starting_balance": 10000, "currency": "USD",
                    "mode": "paper"},
        "risk": {"daily_loss_limit_pct": 0.03},
        "strategies": {"cand-a": {"enabled": False}},
    }),
    "demo_dry_run_rc": 0,
}


def make_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                demo_deploy: bool | None = None,
                spawn=None) -> HopperRunner:
    """Runner rooted at a tmp repo mirror (data/hopper-queue only)."""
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
    # Card 3cc6e06e: default fixture pretends the runner env HAS demo
    # creds, so pre-existing tests keep the dry-run path byte-for-byte;
    # paper-only tests delenv below.
    monkeypatch.setenv(runner_mod.DEMO_CLIENT_ID_ENV, "test-client-id")
    monkeypatch.setenv(runner_mod.DEMO_CLIENT_SECRET_ENV, "test-client-secret")
    return HopperRunner(python_bin="python3", spawn=spawn or fake_spawn,
                        demo_deploy=demo_deploy)


def fake_spawn(cmd: list[str], cwd: Path) -> tuple[int, str]:
    """Fake heavy stages: fabricate the artifacts each stage expects."""
    cmd_str = " ".join(cmd)
    out_dir: Path | None = None
    if "--out-dir" in cmd:
        out_dir = Path(cmd[cmd.index("--out-dir") + 1])
    elif "--summary" in cmd:
        out_dir = Path(cmd[cmd.index("--summary") + 1]).parent
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
    if "run_fanout.py" in cmd_str:
        (out_dir.parent / "run_summary.json").write_text(json.dumps({
            "schema": "fanout_run_summary_v1",
            "funnel": {"completed": 3, "passed_wf_go_nogo": 1},
        }))
        return 0, "fanout ok\n"
    if "ftmo_paper_stage.py" in cmd_str:
        (out_dir / "ftmo_staging.json").write_text(json.dumps({
            "schema": "ftmo_paper_staging_v1", "qualified": FAKE["qualified"],
        }))
        if "--out-config" in cmd:
            Path(cmd[cmd.index("--out-config") + 1]).write_text(FAKE["staged_text"])
        return 0, "staged\n"
    if "optuna_walkforward.py" in cmd_str:
        return 0, "wave-4 Optuna pass: 1 candidates\n"
    if "run_wave5_paper_demo" in cmd_str:
        assert "--dry-run" in cmd, "hopper must never run the demo in real mode"
        if FAKE["demo_dry_run_rc"] != 0:
            return FAKE["demo_dry_run_rc"], "FATAL: dry-run failed\n"
        return 0, "DRY-RUN OK: 1 strategies wired for DEMO (demo.ctraderapi.com):\n"
    return 0, "ok\n"


class CtlRecorder:
    """Mock subprocess.run for the systemctl handoff (AC4: no real unit)."""

    def __init__(self, restart_rc: int = 0, active_state: str = "active"):
        self.calls: list[tuple[list[str], int]] = []
        self.restart_rc = restart_rc
        self.active_state = active_state

    def __call__(self, cmd, capture_output, text, timeout):
        self.calls.append((list(cmd), timeout))
        assert cmd[0] == "systemctl" and "--user" in cmd, cmd
        if "restart" in cmd:
            return types.SimpleNamespace(
                returncode=self.restart_rc, stdout="",
                stderr="" if self.restart_rc == 0 else "Failed to restart unit\n")
        assert "is-active" in cmd, cmd
        return types.SimpleNamespace(returncode=0, stdout=self.active_state + "\n",
                                     stderr="")

    @property
    def restarts(self):
        return [c for c in self.calls if "restart" in c[0]]


def write_roster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                 host: str | None = None) -> Path:
    """Write the C3 roster config the unit loads; patch the module path."""
    roster = {"schema": "demo_roster_v1", "account": ACCT_SLOT_A,
              "transport": "direct", "auto_enable_cap": 2, "strategies": []}
    if host is not None:
        roster["openapi_host"] = host
    p = tmp_path / "demo-roster.yaml"
    p.write_text(yaml.safe_dump(roster), encoding="utf-8")
    monkeypatch.setattr(runner_mod, "DEMO_ROSTER_PATH", p)
    return p


def drop_entry(name: str) -> Path:
    grids = runner_mod._REPO_ROOT / "grids"
    grids.mkdir(parents=True, exist_ok=True)
    (grids / "g.json").write_text("{}")
    (runner_mod._REPO_ROOT / "data").mkdir(exist_ok=True)
    entry = {"wave_id": name, "grid": {"path": "grids/g.json"},
             "data_dir": "data", "priority": 100, "source": "test",
             "created_at": "2026-11-26T00:00:00+00:00"}
    p = runner_mod.PENDING / f"{name}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(entry))
    return p


@pytest.fixture(autouse=True)
def _reset_fake():
    FAKE.update(qualified=["cand-a"],
                staged_text=yaml.safe_dump({
                    "account": {"starting_balance": 10000, "currency": "USD",
                                "mode": "paper"},
                    "risk": {"daily_loss_limit_pct": 0.03},
                    "strategies": {"cand-a": {"enabled": False}}}),
                demo_dry_run_rc=0)
    yield


def test_default_off_no_handoff(tmp_path, monkeypatch):
    """AC3: switch default OFF -> current behavior byte-for-byte."""
    ctl = CtlRecorder()
    monkeypatch.setattr("subprocess.run", ctl)
    write_roster(tmp_path, monkeypatch)
    r = make_runner(tmp_path, monkeypatch)  # no demo_deploy arg
    assert r.demo_deploy is False
    receipt = r.process_wave(drop_entry("w-off"))
    assert receipt["gates"]["ftmo_qualified"] == 1
    assert "demo_deploy" not in receipt  # shape unchanged
    assert ctl.calls == []  # no systemctl, ever
    assert (runner_mod.DONE / "w-off.json").exists()


def test_qualified_zero_dry_run_only(tmp_path, monkeypatch):
    """AC2: qualified=0 -> dry-run only even when the switch is armed."""
    ctl = CtlRecorder()
    monkeypatch.setattr("subprocess.run", ctl)
    write_roster(tmp_path, monkeypatch)
    FAKE["qualified"] = []
    r = make_runner(tmp_path, monkeypatch, demo_deploy=True)
    receipt = r.process_wave(drop_entry("w-zero"))
    assert receipt["gates"]["ftmo_qualified"] == 0
    assert "demo_deploy" not in receipt  # same receipt shape as before
    assert ctl.calls == []
    assert receipt["gates"]["demo_wiring"].startswith("DRY-RUN OK")
    assert (runner_mod.DONE / "w-zero.json").exists()


def test_handoff_records_deployed_set(tmp_path, monkeypatch):
    """AC1+AC4: armed switch + qualifiers + passing dry-run -> mocked
    systemctl restart + is-active; receipt records the deployed set."""
    ctl = CtlRecorder()
    monkeypatch.setattr("subprocess.run", ctl)
    write_roster(tmp_path, monkeypatch)
    r = make_runner(tmp_path, monkeypatch, demo_deploy=True)
    receipt = r.process_wave(drop_entry("w-deploy"))

    # Handoff commands: exact restart, bounded timeouts, then unit probe.
    assert len(ctl.restarts) == 1
    cmd, timeout = ctl.restarts[0]
    assert cmd == ["systemctl", "--user", "restart", "ayumi-demo-roster.service"]
    assert timeout == runner_mod.DEMO_RESTART_TIMEOUT_S
    assert ctl.calls[1][0] == ["systemctl", "--user", "is-active",
                               "ayumi-demo-roster.service"]

    # Deployed set recorded in the receipt.
    block = receipt["demo_deploy"]
    assert block["status"] == "restarted"
    assert block["qualified_ids"] == ["cand-a"]
    assert block["staged_config"] == str(Path(receipt["out_dir"]) / "paper_ftmo_w-deploy.yaml")
    assert Path(block["staged_config"]).is_file()
    assert block["systemctl_exit"] == 0
    assert block["unit_state"] == "active"
    assert block["unit"] == "ayumi-demo-roster.service"

    # gates.demo_wiring keeps its dry-run-first-line shape; the wave done.
    assert receipt["gates"]["demo_wiring"].startswith("DRY-RUN OK")
    assert (runner_mod.DONE / "w-deploy.json").exists()
    log = (tmp_path / "data" / "hopper-queue" / "hopper_log.jsonl").read_text()
    assert '"event": "demo_deploy"' in log or '"event":"demo_deploy"' in log


def test_missing_demo_creds_paper_only(tmp_path, monkeypatch):
    """Card 3cc6e06e option (a): creds absent from runner env (broker-only
    per RULE #2) -> wave completes paper-only instead of failed."""
    r = make_runner(tmp_path, monkeypatch)
    monkeypatch.delenv(runner_mod.DEMO_CLIENT_ID_ENV, raising=False)
    monkeypatch.delenv(runner_mod.DEMO_CLIENT_SECRET_ENV, raising=False)
    receipt = r.process_wave(drop_entry("w-paper-only"))
    assert receipt["gates"]["demo_wiring"].startswith("skipped paper-only")
    assert receipt["mode"] == "paper_only"
    assert (runner_mod.DONE / "w-paper-only.json").exists()
    assert not list(runner_mod.FAILED.glob("*.json"))
    out_dir = Path(receipt["out_dir"])
    marker = out_dir / ".hopper_stage_demo_wiring.done"
    assert marker.exists() and "paper-only" in marker.read_text()
    log = (tmp_path / "data" / "hopper-queue" / "hopper_log.jsonl").read_text()
    assert '"event": "stage_paper_only"' in log or \
        '"event":"stage_paper_only"' in log


def test_paper_only_never_deploys_even_armed(tmp_path, monkeypatch):
    """Paper-only completion must not trigger the C3 deploy handoff."""
    ctl = CtlRecorder()
    monkeypatch.setattr("subprocess.run", ctl)
    write_roster(tmp_path, monkeypatch)
    r = make_runner(tmp_path, monkeypatch, demo_deploy=True)
    monkeypatch.delenv(runner_mod.DEMO_CLIENT_ID_ENV, raising=False)
    monkeypatch.delenv(runner_mod.DEMO_CLIENT_SECRET_ENV, raising=False)
    receipt = r.process_wave(drop_entry("w-paper-nodeploy"))
    assert ctl.calls == []  # no systemctl, ever
    assert "demo_deploy" not in receipt
    assert receipt["mode"] == "paper_only"
    assert (runner_mod.DONE / "w-paper-nodeploy.json").exists()


def test_partial_creds_still_paper_only(tmp_path, monkeypatch):
    """Both client id AND secret are required; one alone is not enough."""
    r = make_runner(tmp_path, monkeypatch)
    monkeypatch.delenv(runner_mod.DEMO_CLIENT_SECRET_ENV, raising=False)
    receipt = r.process_wave(drop_entry("w-partial"))
    assert receipt["mode"] == "paper_only"
    assert receipt["gates"]["demo_wiring"].startswith("skipped paper-only")


def test_live_host_in_staged_config_refused(tmp_path, monkeypatch, capsys):
    """AC5: live-host signal in the staged config -> loud refusal."""
    ctl = CtlRecorder()
    monkeypatch.setattr("subprocess.run", ctl)
    write_roster(tmp_path, monkeypatch)
    FAKE["staged_text"] = yaml.safe_dump({
        "account": {"mode": "paper"},
        "openapi_host": "live.ctraderapi.com",
        "strategies": {},
    })
    r = make_runner(tmp_path, monkeypatch, demo_deploy=True)
    receipt = r.process_wave(drop_entry("w-live-cfg"))
    block = receipt["demo_deploy"]
    assert block["status"] == "refused_live_host"
    assert "live.ctraderapi.com" in block["detail"]
    assert block["systemctl_exit"] is None and block["unit_state"] is None
    assert ctl.calls == []  # no restart
    assert "REFUSED" in capsys.readouterr().err  # loud
    assert (runner_mod.DONE / "w-live-cfg.json").exists()  # refusal != wave failure


def test_live_account_mode_refused(tmp_path, monkeypatch, capsys):
    """AC5: non-paper account mode is a live signal -> refused."""
    ctl = CtlRecorder()
    monkeypatch.setattr("subprocess.run", ctl)
    write_roster(tmp_path, monkeypatch)
    FAKE["staged_text"] = yaml.safe_dump({
        "account": {"mode": "live"}, "strategies": {},
    })
    r = make_runner(tmp_path, monkeypatch, demo_deploy=True)
    receipt = r.process_wave(drop_entry("w-live-mode"))
    assert receipt["demo_deploy"]["status"] == "refused_live_host"
    assert "not paper" in receipt["demo_deploy"]["detail"]
    assert ctl.calls == []
    assert "REFUSED" in capsys.readouterr().err


def test_live_host_in_roster_refused(tmp_path, monkeypatch, capsys):
    """AC5: C3 roster config pinning a non-demo host -> refused."""
    ctl = CtlRecorder()
    monkeypatch.setattr("subprocess.run", ctl)
    write_roster(tmp_path, monkeypatch, host="live.ctraderapi.com")
    r = make_runner(tmp_path, monkeypatch, demo_deploy=True)
    receipt = r.process_wave(drop_entry("w-live-roster"))
    block = receipt["demo_deploy"]
    assert block["status"] == "refused_live_host"
    assert "live.ctraderapi.com" in block["detail"]
    assert ctl.calls == []
    assert "REFUSED" in capsys.readouterr().err
    assert (runner_mod.DONE / "w-live-roster.json").exists()


def test_missing_roster_fails_closed(tmp_path, monkeypatch):
    """AC5 fail closed: unverifiable target (no roster config) -> refusal."""
    ctl = CtlRecorder()
    monkeypatch.setattr("subprocess.run", ctl)
    write_roster(tmp_path, monkeypatch)
    runner_mod.DEMO_ROSTER_PATH.unlink()  # guard must refuse, not crash
    r = make_runner(tmp_path, monkeypatch, demo_deploy=True)
    receipt = r.process_wave(drop_entry("w-no-roster"))
    assert receipt["demo_deploy"]["status"] == "refused_live_host"
    assert "unreadable" in receipt["demo_deploy"]["detail"]
    assert ctl.calls == []


def test_restart_failure_recorded_not_wave_failure(tmp_path, monkeypatch):
    """systemctl non-zero exit -> ledgered restart_failed; wave completes."""
    ctl = CtlRecorder(restart_rc=1)
    monkeypatch.setattr("subprocess.run", ctl)
    write_roster(tmp_path, monkeypatch)
    r = make_runner(tmp_path, monkeypatch, demo_deploy=True)
    receipt = r.process_wave(drop_entry("w-rc1"))
    block = receipt["demo_deploy"]
    assert block["status"] == "restart_failed"
    assert block["systemctl_exit"] == 1
    assert block["unit_state"] is None
    assert len(ctl.calls) == 1  # no is-active probe after failed restart
    assert (runner_mod.DONE / "w-rc1.json").exists()


def test_restart_timeout_recorded(tmp_path, monkeypatch):
    """Bounded timeout: TimeoutExpired -> ledgered restart_failed."""
    ctl = CtlRecorder()

    def timeout_run(cmd, capture_output, text, timeout):
        ctl.calls.append((list(cmd), timeout))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

    monkeypatch.setattr("subprocess.run", timeout_run)
    write_roster(tmp_path, monkeypatch)
    r = make_runner(tmp_path, monkeypatch, demo_deploy=True)
    receipt = r.process_wave(drop_entry("w-timeout"))
    assert receipt["demo_deploy"]["status"] == "restart_failed"
    assert "timed out" in receipt["demo_deploy"]["detail"]
    assert receipt["demo_deploy"]["systemctl_exit"] is None
    assert (runner_mod.DONE / "w-timeout.json").exists()


def test_handoff_requires_passing_dry_run(tmp_path, monkeypatch):
    """AC3: a failing dry-run preflight must prevent any handoff."""
    ctl = CtlRecorder()
    monkeypatch.setattr("subprocess.run", ctl)
    write_roster(tmp_path, monkeypatch)
    FAKE["demo_dry_run_rc"] = 2
    r = make_runner(tmp_path, monkeypatch, demo_deploy=True)
    result = r.process_wave(drop_entry("w-dryfail"))
    assert result["status"] == "failed"
    assert ctl.calls == []  # handoff never ran
    assert (runner_mod.FAILED / "w-dryfail.json").exists()


def test_env_var_arms_switch(tmp_path, monkeypatch):
    """HOPPER_DEMO_DEPLOY=1 is the launch-time arm; default stays OFF."""
    monkeypatch.delenv(runner_mod.DEMO_DEPLOY_ENV, raising=False)
    assert HopperRunner(python_bin="python3", spawn=fake_spawn).demo_deploy is False
    monkeypatch.setenv(runner_mod.DEMO_DEPLOY_ENV, "1")
    assert HopperRunner(python_bin="python3", spawn=fake_spawn).demo_deploy is True
    # Envelopes cannot arm it: no envelope field is consulted.
    monkeypatch.setenv(runner_mod.DEMO_DEPLOY_ENV, "")
    assert HopperRunner(python_bin="python3", spawn=fake_spawn).demo_deploy is False
