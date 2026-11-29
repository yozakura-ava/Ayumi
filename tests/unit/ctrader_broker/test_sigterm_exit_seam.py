"""Card af0b0301 (r2 / AC3) — engine SIGTERM handler exits the process.

Root cause (live deploy, journal 11:36:25.014→11:36:25.246, SIGKILL at
11:37:10): the systemd entrypoint (run_wave5_paper_demo.py) parks its main
loop on its own ``stop`` threading.Event, but
``ForwardTestEngine.start()`` overwrites the entrypoint's
SIGTERM/SIGINT handlers with ``_on_shutdown``. The old handler ran
``stop()`` (final heartbeat + persistence + "Forward test stopped" log,
journal-verified) and then RETURNED — the entrypoint's own stop event was
never set (shadowed), its main loop parked forever, systemd hit the 45s
stop-sigterm timeout and SIGKILLed the service ("engine stopped" log never
printed). Same roster-SIGKILL class as T0 (scope item 3 / AC3).

Target: ``_on_shutdown`` invokes the module-level ``_hard_exit`` seam with
code 0 EXACTLY ONCE, after ``stop()`` has fully completed — the engine's
service-runner contract: SIGTERM → engine stopped → process exits 0.
Tests patch the seam; a real ``os._exit`` is never executed. Also keeps
the ``stop()`` ``_running``-guard idempotency contract green.
"""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest
from adapters.ctrader import forward_test_engine as fte
from adapters.ctrader.forward_test_engine import (
    ForwardTestConfig,
    ForwardTestEngine,
    ForwardTestHealth,
)


def _minimal_engine(tmp_path, *, running: bool) -> ForwardTestEngine:
    """Bare ``__new__`` engine with exactly the attrs real ``stop()`` touches."""
    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._config = ForwardTestConfig()
    engine._health = ForwardTestHealth()
    engine._running = running
    engine._stop_health_monitor = threading.Event()
    engine._health_monitor_thread = None
    engine._lock = threading.RLock()
    engine._current_bar = {}
    engine._collector = None
    engine._market_feed = None
    engine._paper_trader = None
    engine._start_time = None
    engine._heartbeat_file = str(tmp_path / "heartbeat.json")
    return engine


def test_on_shutdown_running_engine_stops_then_exits_zero(tmp_path, monkeypatch):
    """Running engine: _on_shutdown runs real stop() to completion, then the
    exit seam fires exactly once with 0."""
    engine = _minimal_engine(tmp_path, running=True)
    seam_calls: list[tuple] = []

    def _fake_seam(code: int) -> None:
        # Record engine state AT SEAM TIME: stop() must already have
        # completed (running flag cleared) before the process exit runs.
        seam_calls.append((code, engine._running))

    monkeypatch.setattr(fte, "_hard_exit", _fake_seam)

    engine._on_shutdown(15, None)  # 15 = SIGTERM

    # Real stop() side effects happened BEFORE the seam (ordering proof):
    assert engine._running is False
    assert engine._stop_health_monitor.is_set()
    assert (tmp_path / "heartbeat.json").exists()  # final heartbeat written
    # Exit seam: exactly once, code 0, invoked after stop completed.
    assert seam_calls == [(0, False)]


def test_on_shutdown_already_stopped_exits_zero_stop_noops(tmp_path, monkeypatch):
    """Already-stopped engine: stop() no-ops at the _running guard (no
    teardown, no heartbeat rewrite) and the exit seam still fires with 0."""
    engine = _minimal_engine(tmp_path, running=False)
    # Instance-level spy shadows the method: a no-op stop must never reach it.
    engine._write_heartbeat = MagicMock()
    seam_calls: list[int] = []
    monkeypatch.setattr(fte, "_hard_exit", lambda code: seam_calls.append(code))

    engine._on_shutdown(15, None)  # 15 = SIGTERM

    assert engine._running is False  # guard untouched
    engine._write_heartbeat.assert_not_called()  # stop no-op'd
    assert seam_calls == [0]  # process exit still happens, exactly once, 0


def test_stop_twice_is_idempotent(tmp_path):
    """Existing contract: stop() twice — second call is a silent no-op
    (_running guard), no error, no duplicate teardown."""
    engine = _minimal_engine(tmp_path, running=True)

    engine.stop()
    assert engine._running is False
    assert engine._stop_health_monitor.is_set()
    first_heartbeat_mtime = (tmp_path / "heartbeat.json").stat().st_mtime_ns

    engine.stop()  # must no-op via the _running guard

    assert engine._running is False
    assert (
        tmp_path / "heartbeat.json"
    ).stat().st_mtime_ns == first_heartbeat_mtime  # no second write


@pytest.mark.parametrize("sig", [2, 15])  # SIGINT, SIGTERM
def test_on_shutdown_exits_zero_for_both_signals(tmp_path, monkeypatch, sig):
    """The service-runner contract covers both registered signals."""
    engine = _minimal_engine(tmp_path, running=True)
    seam_calls: list[int] = []
    monkeypatch.setattr(fte, "_hard_exit", lambda code: seam_calls.append(code))

    engine._on_shutdown(sig, None)

    assert seam_calls == [0]
