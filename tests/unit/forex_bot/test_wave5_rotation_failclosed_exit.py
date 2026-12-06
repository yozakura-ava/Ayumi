"""Card 5e9afde7 (b) — roster clean-stop hang: fail-closed rotation exit.

DEFECT (live, 2026-12-06 00:44Z): the wave-5 paper roster hit its 24h
proactive rotation, logged 'requesting clean stop', and then WEDGED —
PID alive, zero log lines for ~4h, waiting on broker IPC that never
recovered. Two gaps:
  1. run_wave5_paper_demo's launcher loop waited ONLY on SIGINT/SIGTERM —
     it never noticed the engine had self-stopped, so the process never
     exited for systemd to restart it;
  2. engine.stop() early-returns when ``_running`` is already False — but
     the rotation/circuit-breaker paths set ``_running=False`` themselves
     (from the health-monitor thread, to avoid a self-join deadlock) and
     rely on the launcher's stop() call for the FULL teardown (bar
     finalization + final engine_running=False heartbeat), which therefore
     never ran.

FIX under test:
  - stop() runs the full teardown for self-stopped engines (idempotent via
    ``_stopped``; never-started engines remain a no-op via
    ``_ever_started``);
  - the launcher's loop polls ``engine.is_running`` and exits;
  - ``_stop_engine_bounded`` bounds the teardown: a stop that cannot
    complete (dead broker IPC) fails CLOSED via hard-exit so systemd
    restarts the unit — never a silent wedge.

Scoped (HR5): stub engines + a real light ForwardTestEngine with empty
strategies; no network, no broker, no engine.start().
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

_SPEC = importlib.util.spec_from_file_location(
    "run_wave5_paper_demo", REPO / "src" / "forex_bot" / "run_wave5_paper_demo.py"
)
runner = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(runner)

from adapters.ctrader.forward_test_engine import ForwardTestConfig, ForwardTestEngine


# ── _stop_engine_bounded: bounded, fail-closed teardown ─────────────────────


class StubEngine:
    def __init__(self, stop_fn=None):
        self.stop_called = threading.Event()
        self.is_running = True
        self._stop_fn = stop_fn

    def stop(self):
        self.stop_called.set()
        if self._stop_fn is not None:
            self._stop_fn()


def test_bounded_stop_completes_normally():
    engine = StubEngine()
    runner._stop_engine_bounded(engine, timeout_s=5.0)
    assert engine.stop_called.is_set()


def test_bounded_stop_fail_closed_when_stop_hangs(monkeypatch):
    """The 00:44Z wedge shape: stop() blocks forever (dead broker IPC).
    The bound must fail CLOSED — hard-exit code 3 so systemd restarts."""

    def hang():
        time.sleep(60.0)

    engine = StubEngine(stop_fn=hang)
    exits: list[int] = []
    monkeypatch.setattr("os._exit", lambda code: exits.append(code))
    runner._stop_engine_bounded(engine, timeout_s=0.2)
    assert exits == [3]


def test_bounded_stop_returns_after_stop_raises(monkeypatch):
    def boom():
        raise RuntimeError("teardown exploded")

    engine = StubEngine(stop_fn=boom)
    exits: list[int] = []
    monkeypatch.setattr("os._exit", lambda code: exits.append(code))
    runner._stop_engine_bounded(engine, timeout_s=5.0)
    assert exits == []  # raised stop is logged, not a fail-closed exit


# ── engine.stop(): full teardown for self-stopped engines ───────────────────


def _make_engine() -> ForwardTestEngine:
    cfg = ForwardTestConfig(
        symbol="EURUSD",
        symbols=["EURUSD"],
        live_mode=False,
        execution_mode="paper",
        openapi_host="demo.ctraderapi.com",
    )
    return ForwardTestEngine(config=cfg, strategies=[])


def test_stop_runs_full_teardown_after_self_stop(tmp_path, monkeypatch):
    """Rotation/circuit-breaker set _running=False themselves; the
    launcher's stop() must still finalize bars + write the final
    heartbeat (engine_running=false) — the file the ops watchdog reads."""
    engine = _make_engine()
    hb = tmp_path / "heartbeat_trading.json"
    engine._heartbeat_file = str(hb)
    # Engine 'started' once (launcher contract), then self-stopped:
    engine._ever_started = True
    engine._running = False

    engine.stop()

    assert engine._stopped is True
    assert hb.exists()
    payload = json.loads(hb.read_text())
    assert payload.get("engine_running") is False


def test_stop_idempotent_after_self_stop(tmp_path):
    engine = _make_engine()
    engine._heartbeat_file = str(tmp_path / "hb.json")
    engine._ever_started = True
    engine._running = False
    engine.stop()
    engine.stop()  # second call must be a clean no-op
    assert engine._stopped is True


def test_stop_noop_for_never_started_engine(tmp_path):
    """Previous behavior preserved: stop() on a never-started engine is a
    no-op — no heartbeat file materializes."""
    engine = _make_engine()
    hb = tmp_path / "heartbeat_trading.json"
    engine._heartbeat_file = str(hb)
    engine.stop()
    assert not hb.exists()
