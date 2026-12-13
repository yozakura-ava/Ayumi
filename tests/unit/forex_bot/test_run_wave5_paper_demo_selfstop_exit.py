"""Card 6f233b97 — roster self-stop must exit 3 so systemd restarts it.

DEFECT (incident 98c36e1d, 2026-12-08): both roster units are
Restart=on-failure, but the launcher loop's self-stop branch (card
5e9afde7, commit 3daa010a) fell through to ``return 0`` — exit 0 never
restarts, so a rotation or reconnect-breaker self-stop stranded the units
for 38h.

Contract as code (unit headers, card 5f367c7c):
  0 clean stop; 1 duplicate-start lock; 2 human-required;
  3 restart-intended self-stop; * unexpected = auto-restart.

Slot B's unit sets ``RestartPreventExitStatus='1 2'`` — exits 1 and 2
NEVER restart there — so the self-stop code must be exactly 3.

ACs under test:
  (a/b/f) rotation AND reconnect-breaker self-stops return 3 (the runner
          cannot distinguish the two causes — both surface as
          ``is_running`` False — so the same test covers both) after a
          completed bounded teardown; asserted == 3 and not in {0, 1, 2}.
  (c/g)   SIGTERM/SIGINT wins: exit 0, even when the engine also
          self-stopped (signal during teardown).
  (d)     a globally-killed (tripped) kill switch does NOT make the
          runner exit or restart: the loop stays alive until operator
          stop and then returns 0. Ava's T0 read: kill-switch activation
          sites (ftmo_guard.py:618/623, position_monitor.py:643,
          open_api_spot_feed.py:2960) flip order-blocking state only and
          never set engine._running=False.

Scoped (HR5): stub engines + heavily stubbed runner dependencies; a real
KillSwitchManager state file for AC (d). No network, no broker, no
engine.start() side effects.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

_SPEC = importlib.util.spec_from_file_location(
    "run_wave5_paper_demo_selfstop", REPO / "src" / "forex_bot" / "run_wave5_paper_demo.py"
)
runner = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(runner)


# ── contract-as-code: the module constant ────────────────────────────────────


def test_selfstop_exit_constant_is_three():
    # Slot B's unit sets RestartPreventExitStatus='1 2' — exit 1 or 2 never
    # restarts there; exit 0 never restarts on either roster unit
    # (Restart=on-failure). Only 3 (or any unexpected code) restarts.
    assert runner.EXIT_RESTART_INTENDED_SELF_STOP == 3
    assert runner.EXIT_RESTART_INTENDED_SELF_STOP not in {0, 1, 2}


# ── harness: drive main() with stubbed dependencies ─────────────────────────


class _FastEvent(threading.Event):
    """Loop spin must not actually sleep 5s per poll in tests."""

    def wait(self, timeout=None):  # noqa: D102
        return True


class FakeEngine:
    """Launcher-contract stub: start() bool, is_running flag, stop()."""

    def __init__(self, self_stop=False):
        self._self_stop = self_stop
        self._running = True
        self.start_called = False
        self.stop_called = False

    def start(self):
        self.start_called = True
        if self._self_stop:
            self._running = False  # rotation/breaker self-stop shape
        return True

    @property
    def is_running(self):
        return self._running

    def stop(self):
        self.stop_called = True


@contextmanager
def _fake_pid_lock(_path):
    yield types.SimpleNamespace(write_pid=lambda: None)


class _FakeCredMgr:
    def __init__(self, *a, **k):
        pass

    def legacy_env_keys(self):
        return []

    def load(self):
        return {f: "x" for f in runner._REQUIRED_CREDENTIAL_FIELDS}


@pytest.fixture()
def runner_harness(monkeypatch, tmp_path):
    """Patch every heavy dependency main() touches; return a capture dict."""
    cap: dict = {"signal_handlers": {}, "bounded_stop_cb": None, "engines": [],
                 "engine_self_stop": False}

    monkeypatch.setenv("AYUMI_ROSTER_LOCK", str(tmp_path / "lock.pid"))

    def _fake_signal(signum, handler):
        cap["signal_handlers"][signum] = handler

    monkeypatch.setattr(runner, "sig", types.SimpleNamespace(
        signal=_fake_signal, SIGINT=2, SIGTERM=15))
    monkeypatch.setattr(runner, "threading", types.SimpleNamespace(
        Event=_FastEvent, Thread=threading.Thread))
    monkeypatch.setattr(runner, "acquire_pid_lock", _fake_pid_lock)
    monkeypatch.setattr(runner, "CredentialManager", _FakeCredMgr)
    monkeypatch.setattr(runner, "_build_strategies", lambda: ["stub-strategy"])
    monkeypatch.setattr(runner, "_build_strategies_roster",
                        lambda cfg: (["stub-strategy"], ["EURUSD"], 5, None))
    monkeypatch.setattr(runner, "_resolve_transport", lambda flag, cfg: "direct")
    monkeypatch.setattr(runner, "_load_symbol_lot_sizes", lambda path=None: {})

    def _fake_engine_factory(*a, **k):
        eng = FakeEngine(self_stop=bool(cap["engine_self_stop"]))
        cap["engines"].append(eng)
        return eng

    monkeypatch.setattr(runner, "ForwardTestEngine", _fake_engine_factory)
    # Legacy path reads an undefined `strategy_timeframes` local (pre-existing
    # on main, unreachable in live roster mode) — stub the config constructor
    # so the launcher decision logic is what's under test.
    monkeypatch.setattr(runner, "ForwardTestConfig",
                        lambda **k: types.SimpleNamespace(**k))
    monkeypatch.setattr(runner, "attach_live_blend_runner", lambda *a, **k: None)

    def _fake_bounded_stop(engine, timeout_s=0.0):
        engine.stop()
        if cap["bounded_stop_cb"] is not None:
            cap["bounded_stop_cb"]()

    monkeypatch.setattr(runner, "_stop_engine_bounded", _fake_bounded_stop)
    monkeypatch.setattr(runner, "_stop_summary_line", lambda engine: "stopped")
    return cap


def _write_roster(tmp_path, **extra):
    """Minimal valid roster config. NOTE: legacy (--legacy) mode is broken
    on main (UnboundLocalError: strategy_timeframes, runner L847, pre-existing
    and out of scope) — all main() tests therefore drive the roster path."""
    body = [
        "schema: demo_roster_v1\n",
        "account: TESTACCT1\n",
        "strategies:\n",
        "  - candidate_id: stub\n",
        "    enabled: true\n",
    ]
    body += [f"{k}: {v}\n" for k, v in extra.items()]
    roster = tmp_path / f"roster_{len(list(tmp_path.glob('roster_*.yaml')))}.yaml"
    roster.write_text("".join(body))
    return roster


def _main_in_thread(argv):
    out: dict = {}

    def _target():
        out["rc"] = runner.main(argv)

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    return t, out


# ── AC a/b/f: rotation and reconnect-breaker self-stops return 3 ────────────


def test_engine_self_stop_returns_3(runner_harness, tmp_path):
    """Rotation (engine L6042) and reconnect breaker (L6402) both surface
    to the launcher as is_running False — the launcher must exit 3 so
    Restart=on-failure fires on BOTH roster units (slot B prevents 1/2)."""
    runner_harness["engine_self_stop"] = True
    rc = runner.main(["--config", str(_write_roster(tmp_path))])
    assert rc == runner.EXIT_RESTART_INTENDED_SELF_STOP
    assert rc == 3
    assert rc not in {0, 1, 2}


def test_roster_mode_engine_self_stop_returns_3(runner_harness, tmp_path):
    """Non-legacy (--config roster) path takes the same exit-3 decision."""
    runner_harness["engine_self_stop"] = True
    rc = runner.main(["--config", str(_write_roster(tmp_path))])
    assert rc == runner.EXIT_RESTART_INTENDED_SELF_STOP
    assert rc == 3
    assert rc not in {0, 1, 2}


# ── AC c/g: operator SIGTERM/SIGINT wins ────────────────────────────────────


def test_operator_sigterm_returns_0(runner_harness, tmp_path):
    """Engine keeps running; operator SIGTERM stops it — exit 0 (clean
    stop; the unit must stay down)."""
    t, out = _main_in_thread(["--config", str(_write_roster(tmp_path))])
    # Wait for the loop to install handlers, then deliver the signal.
    for _ in range(500):
        if runner_harness["signal_handlers"]:
            break
        threading.Event().wait(0.01)
    assert 15 in runner_harness["signal_handlers"]
    runner_harness["signal_handlers"][15](None, None)  # SIGTERM
    t.join(timeout=10)
    assert out.get("rc") == 0
    assert runner_harness["engines"][0].stop_called


def test_signal_during_teardown_wins_over_self_stop(runner_harness, tmp_path):
    """AC (g): engine self-stopped AND SIGTERM lands during the bounded
    teardown — the operator asked the unit DOWN, so exit 0, never 3."""
    runner_harness["bounded_stop_cb"] = lambda: (
        runner_harness["signal_handlers"][15](None, None))
    runner_harness["engine_self_stop"] = True
    rc = runner.main(["--config", str(_write_roster(tmp_path))])
    assert rc == 0


# ── AC d: globally-killed kill switch does NOT exit or restart ──────────────


def test_globally_killed_kill_switch_keeps_runner_alive(runner_harness, tmp_path):
    """With the kill switch GLOBALLY KILLED (real KillSwitchManager state
    file), the running engine stays up: the runner loop keeps polling,
    never exits on its own, and only the operator stop ends it — with 0
    (not 3). The kill switch flips order-blocking state; it never sets
    engine._running=False, so Restart=on-failure must NOT fire."""
    from adapters.ctrader.kill_switch import KillSwitchManager

    ks_dir = tmp_path / "ks"
    ks_dir.mkdir()
    ks = KillSwitchManager(state_dir=str(ks_dir), disabled=False)
    ks.activate_global_kill(reason="test", triggered_by="pytest",
                            close_positions=False)
    assert ks.is_globally_killed() is True

    roster = tmp_path / "roster.yaml"
    roster.write_text(
        "schema: demo_roster_v1\n"
        "account: TESTACCT1\n"
        "kill_switch_enforce: true\n"
        f"kill_switch_state_dir: {ks_dir}\n"
        "strategies:\n"
        "  - candidate_id: stub\n"
        "    enabled: true\n"
    )
    t, out = _main_in_thread(["--config", str(roster)])
    for _ in range(500):
        if runner_harness["signal_handlers"]:
            break
        threading.Event().wait(0.01)
    eng = runner_harness["engines"][0]
    # Kill switch active, engine still running, runner still alive:
    assert eng.is_running is True
    assert t.is_alive()
    eng.stop_called_probe = True
    runner_harness["signal_handlers"][15](None, None)  # operator SIGTERM
    t.join(timeout=10)
    assert out.get("rc") == 0
    assert eng.stop_called
