"""Card 5e9afde7 (a) — broker TCP reconnect-loop wedge self-heal.

DEFECT (live, 2026-12-05 19:14Z → 2026-12-06 05:00Z, ~294k journal events):
a dropped cTrader session's Twisted ``ClientService`` auto-retried the raw
socket forever (clean ConnectionDone each time, state pinned
'reconnecting'), because:
  1. the vendored SDK's ``Client.stopService`` is gated on
     ``self.running and self.isConnected`` — while the socket is DOWN it is
     a silent no-op, so the retry machine was UNSTOPPABLE via the normal
     API (and ``cTraderSession.disconnect()`` called exactly that); and
  2. ``BrokerSessionOwner._watch_job`` dropped the dead session object
     without stopping it — an orphaned client kept storming the reactor
     even after the owner built a fresh session.

FIX under test here:
  - ``_stop_client_retries`` stops the retry machine unconditionally via
    the Twisted base class (bypassing the isConnected-gated SDK override);
  - ``cTraderSession._on_tcp_disconnected`` schedules that stop (next
    reactor iteration — no re-entrancy into the disconnect callback);
  - ``cTraderSession.disconnect()`` uses the same base-class stop;
  - the owner's drop path disconnects the orphaned session before
    dropping the reference, contained (never blocks recovery).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "src" / "forex_bot"))

from adapters.ctrader import session as session_mod
from adapters.ctrader.protocols import SessionState
from adapters.ctrader.session import cTraderSession


class FakeReactor:
    """Records callFromThread scheduling; does NOT auto-execute."""

    def __init__(self) -> None:
        self.running = True
        self.calls: list[tuple] = []

    def callFromThread(self, fn, *args, **kwargs) -> None:
        self.calls.append((fn, args, kwargs))

    def run_all(self) -> None:
        calls, self.calls = self.calls, []
        for fn, args, kwargs in calls:
            fn(*args, **kwargs)


def make_session() -> cTraderSession:
    store = MagicMock()
    store.get.return_value = SimpleNamespace(account_id=123)
    return cTraderSession(
        token_lifecycle=MagicMock(),
        credential_store=store,
    )


@pytest.fixture()
def fake_reactor(monkeypatch) -> FakeReactor:
    fr = FakeReactor()
    monkeypatch.setattr(session_mod, "reactor", fr)
    return fr


# ── _stop_client_retries: the unstoppable-storm fix ─────────────────────────


def test_stop_client_retries_bypasses_sdk_isconnected_gate(monkeypatch):
    """The SDK override is a no-op while disconnected; the base call must
    still stop the machine — this is exactly the pinned-'reconnecting'
    storm state."""
    base = MagicMock()
    monkeypatch.setattr(session_mod, "_TwistedClientService", base)
    client = MagicMock()
    client.running = True
    client.isConnected = False  # socket DOWN — SDK stopService() no-ops here
    session_mod._stop_client_retries(client)
    base.stopService.assert_called_once_with(client)


def test_stop_client_retries_never_raises(monkeypatch):
    base = MagicMock()
    base.stopService.side_effect = RuntimeError("machine already stopped")
    monkeypatch.setattr(session_mod, "_TwistedClientService", base)
    session_mod._stop_client_retries(MagicMock())  # must not raise


# ── _on_tcp_disconnected: drop stops the retry loop ─────────────────────────


def test_tcp_disconnect_schedules_retry_stop(fake_reactor, monkeypatch):
    base = MagicMock()
    monkeypatch.setattr(session_mod, "_TwistedClientService", base)
    session = make_session()
    client = MagicMock()
    session._client = client
    session._state = SessionState.SUBSCRIBED

    session._on_tcp_disconnected(reason="ConnectionDone")

    assert session.state is SessionState.RECONNECTING
    assert len(fake_reactor.calls) == 1
    fake_reactor.run_all()
    base.stopService.assert_called_once_with(client)


def test_tcp_disconnect_no_client_no_schedule(fake_reactor):
    session = make_session()
    session._client = None
    session._state = SessionState.SUBSCRIBED
    session._on_tcp_disconnected(reason="ConnectionDone")
    assert session.state is SessionState.RECONNECTING
    assert fake_reactor.calls == []


# ── disconnect(): teardown works while the socket is down ───────────────────


def test_disconnect_stops_client_even_when_disconnected(fake_reactor, monkeypatch):
    """Live wedge shape: session dropped (isConnected=False) and only THEN
    torn down — the old code called the SDK's no-op stopService and the
    retry storm survived the disconnect()."""
    base = MagicMock()
    monkeypatch.setattr(session_mod, "_TwistedClientService", base)
    session = make_session()
    client = MagicMock()
    client.isConnected = False
    session._client = client
    session._state = SessionState.RECONNECTING

    session.disconnect()

    assert session.state is SessionState.DISCONNECTED
    assert session.client is None
    assert len(fake_reactor.calls) == 1
    fake_reactor.run_all()
    base.stopService.assert_called_once_with(client)


# ── owner drop path: orphaned session is stopped ────────────────────────────
# Reuses the test_session_owner.py harness shape (fakes, no reactor).


class FakeSession:
    def __init__(self) -> None:
        self._state = SessionState.DISCONNECTED
        self.connect_calls = 0
        self.disconnects = 0
        self.disconnect_exc: Exception | None = None

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def is_operational(self) -> bool:
        return self._state in (SessionState.CONNECTED, SessionState.SUBSCRIBED)

    def connect(self) -> bool:
        self.connect_calls += 1
        self._state = SessionState.CONNECTED
        return True

    def disconnect(self) -> None:
        self.disconnects += 1
        if self.disconnect_exc is not None:
            raise self.disconnect_exc
        self._state = SessionState.DISCONNECTED


def _make_owner(tmp_path: Path, session: FakeSession):
    from ctrader_broker.config import BrokerConfig
    from ctrader_broker.session_owner import BrokerSessionOwner

    store = MagicMock()
    store.get.return_value = SimpleNamespace(account_id=123)
    config = BrokerConfig(
        root=tmp_path,
        watch_interval_s=0.02,
        reconnect_base_s=0.02,
        reconnect_cap_s=0.05,
    )
    return BrokerSessionOwner(
        config,
        session_factory=lambda: session,
        credential_store=store,
        token_lifecycle=MagicMock(),
    )


def _drive(owner, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        owner.fire_due()
        time.sleep(0.005)


def test_owner_drop_path_stops_orphaned_session(tmp_path):
    """AC: after a live→drop transition the orphaned session's disconnect()
    runs exactly once BEFORE the reference is dropped — the orphan's
    ClientService retry loop must not survive the owner's recovery."""
    session = FakeSession()
    owner = _make_owner(tmp_path, session)
    owner.start()
    _drive(owner, 0.3)
    assert session.is_operational
    assert session.disconnects == 0

    session._state = SessionState.RECONNECTING  # simulated ConnectionDone
    _drive(owner, 0.6)

    assert session.disconnects == 1  # orphan stopped, not leaked
    assert session.is_operational  # fresh connect recovered the session
    assert session.connect_calls >= 2


def test_owner_recovery_survives_disconnect_failure(tmp_path):
    """AC: an orphan whose disconnect() RAISES must not block recovery —
    the reconnect still proceeds (contained failure)."""
    session = FakeSession()
    session.disconnect_exc = RuntimeError("already stopped")
    owner = _make_owner(tmp_path, session)
    owner.start()
    _drive(owner, 0.3)
    session._state = SessionState.RECONNECTING
    _drive(owner, 0.6)
    assert session.is_operational
    assert session.connect_calls >= 2
