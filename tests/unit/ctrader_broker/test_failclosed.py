"""CB1 fail-closed enforcement tests — AC-2 + AC-3.

Covers:
* consumer-side loud failure (socket absent → BrokerUnavailableError, exit 3)
* server-side ownership (flock) refusing a second owner, exit 2
* in-process single-session invariant (SharedConnectionError)
* run_broker exit-code contract (0 / 2)
* AST enforcement: the consumer surface (client.py) has NO direct-connect
  path; adapter imports are confined to session_owner.py / service.py.
"""

from __future__ import annotations

import ast
import io
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from adapters.ctrader.connection_manager import ConnectionManager, SharedConnectionError
from adapters.ctrader.connection_state import ConnectionStateManager
from adapters.ctrader.session import SessionAuthError
from ctrader_broker import BrokerClient, BrokerOwnershipError, BrokerUnavailableError
from ctrader_broker.client import broker_status_or_die
from ctrader_broker.config import BrokerConfig
from ctrader_broker.ownership import SessionOwnership
from ctrader_broker.service import Components, run_broker

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)

# ── AC-3: broker down → consumer fails LOUD, exit nonzero ───────────────────


def test_client_socket_absent_raises_loud(tmp_path) -> None:
    client = BrokerClient(tmp_path / "missing.sock")
    with pytest.raises(BrokerUnavailableError) as excinfo:
        client.status()
    # The error itself must carry the fail-closed rule — no silent hints of a
    # fallback.
    assert "FORBIDDEN" in str(excinfo.value)


def test_broker_status_or_die_exits_nonzero_when_down(tmp_path) -> None:
    out, err = io.StringIO(), io.StringIO()
    code = broker_status_or_die(tmp_path / "missing.sock", out=out, err=err)
    assert code == 3  # nonzero: no silent degradation
    assert "BROKER DOWN" in err.getvalue()


def test_broker_status_or_die_exits_nonzero_on_error_envelope(tmp_path) -> None:
    from ctrader_broker.errors import BrokerNotConnectedError
    from ctrader_broker.ipc import BrokerIPCServer

    def failing(method: str, params: dict, client_id: int = 0) -> dict:
        raise BrokerNotConnectedError("session not operational")

    srv = BrokerIPCServer(tmp_path / "err.sock", failing)
    srv.start()
    stop = threading.Event()

    def loop() -> None:
        while not stop.is_set():
            srv.poll(0.01)

    pump_thread = threading.Thread(target=loop, daemon=True)
    pump_thread.start()
    try:
        out, err = io.StringIO(), io.StringIO()
        code = broker_status_or_die(tmp_path / "err.sock", out=out, err=err)
        assert code == 3
        assert "PROTOCOL ERROR" in err.getvalue()
    finally:
        stop.set()
        pump_thread.join(timeout=2.0)
        srv.close()


# ── AC-2 (server-wide): ownership flock refuses a second owner ──────────────


def test_ownership_second_holder_fails_loud(tmp_path) -> None:
    lock_path = tmp_path / "data" / "ctrader-broker.pid"
    first = SessionOwnership(lock_path)
    first.acquire()
    try:
        second = SessionOwnership(lock_path)
        with pytest.raises(BrokerOwnershipError, match="ownership REFUSED"):
            second.acquire()
    finally:
        first.release()
    # After release the lock is free again.
    reclaimer = SessionOwnership(lock_path)
    reclaimer.acquire()
    reclaimer.release()


def test_ownership_reclaims_after_crash_without_release(tmp_path) -> None:
    """A dead holder (no release) never blocks the next broker start."""
    lock_path = tmp_path / "data" / "ctrader-broker.pid"
    doomed = SessionOwnership(lock_path)
    doomed.acquire()
    # Simulate process death: close the fd WITHOUT release() — the kernel
    # drops the flock on close, exactly as it would on process exit.
    os.close(doomed._fd)  # noqa: SLF001 — simulating kernel-released lock
    doomed._fd = None  # noqa: SLF001
    reclaimer = SessionOwnership(lock_path)
    reclaimer.acquire()
    reclaimer.release()


# ── AC-2 (in-process): second market-client registration refused ────────────


def test_second_market_client_registration_refused() -> None:
    manager = ConnectionManager()
    state = ConnectionStateManager("broker-market")
    manager.register("market_data", state)
    manager.register_market_client(object(), owner="ctrader-broker")
    with pytest.raises(SharedConnectionError, match="second login refused"):
        manager.register_market_client(object(), owner="rogue-engine-path")
    manager.stop()


# ── run_broker exit-code contract ───────────────────────────────────────────


def _fake_components(session, *, account_id: int = ACCT_SLOT_A) -> Components:
    store = MagicMock()
    store.get.return_value = SimpleNamespace(
        client_id="c", client_secret="s", access_token="t", refresh_token="r",
        account_id=account_id, trader_login=account_id, expires_at=None,
    )
    lifecycle = MagicMock()
    lifecycle.expires_at = datetime.now(timezone.utc) + timedelta(days=20)
    lifecycle.ensure_valid.return_value = "t"
    return Components(
        credential_store=store,
        token_lifecycle=lifecycle,
        session_factory=lambda: session,
    )


def _test_config(tmp_path: Path) -> BrokerConfig:
    return BrokerConfig(
        root=tmp_path,
        watch_interval_s=0.05,
        token_check_interval_s=3600.0,
        reconnect_base_s=0.05,
        reconnect_cap_s=0.2,
    )


def test_run_broker_clean_stop_exit0_and_status_connected(tmp_path) -> None:
    from adapters.ctrader.protocols import SessionState  # noqa: PLC0415

    class OkSession:
        def __init__(self) -> None:
            self._state = SessionState.DISCONNECTED
            self.calls = 0
            self.disconnects = 0

        @property
        def state(self) -> SessionState:
            return self._state

        @property
        def is_operational(self) -> bool:
            return self._state in (SessionState.CONNECTED, SessionState.SUBSCRIBED)

        def connect(self) -> bool:
            self.calls += 1
            self._state = SessionState.CONNECTED
            return True

        def disconnect(self) -> None:
            self.disconnects += 1
            self._state = SessionState.DISCONNECTED

    session = OkSession()
    config = _test_config(tmp_path)
    stop_event = threading.Event()
    holder: dict[str, int] = {}

    def target() -> None:
        holder["code"] = run_broker(config, _fake_components(session), stop_event=stop_event)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    try:
        # AC-1: unit-style start → socket appears → IPC status connected+TTL.
        wait_until(lambda: config.resolved_socket_path.exists(), msg="socket never appeared")
        client = BrokerClient(config.resolved_socket_path)
        wait_until(
            lambda: client.status().get("connected") is True,
            msg="status never reported connected",
        )
        status = client.status()
        assert status["token"]["ttl_s"] is not None  # TTL reported
        assert status["session_state"] == "connected"
        assert client.ping()["connected"] is True
        health = client.health()
        assert health["checks"]["ownership"] is True
    finally:
        stop_event.set()
        thread.join(timeout=5)
    assert holder.get("code") == 0
    assert session.disconnects == 1  # clean teardown
    assert not config.resolved_socket_path.exists()  # socket removed


def test_run_broker_ownership_conflict_exit2(tmp_path) -> None:
    config = _test_config(tmp_path)
    squatter = SessionOwnership(config.pid_lock_path)
    squatter.acquire()
    holder: dict[str, int] = {}

    def target() -> None:
        holder["code"] = run_broker(
            config, _fake_components(_DeadSession()), stop_event=threading.Event()
        )

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout=5)
    squatter.release()
    assert holder.get("code") == 2  # loud, human-required, kept-down


def test_run_broker_auth_halt_exit2(tmp_path) -> None:
    session = _DeadSession()
    config = _test_config(tmp_path)
    holder: dict[str, int] = {}

    def target() -> None:
        holder["code"] = run_broker(config, _fake_components(session), stop_event=threading.Event())

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert holder.get("code") == 2
    assert session.connect_calls <= 2  # no silent retry loop


class _DeadSession:
    def __init__(self) -> None:
        self.connect_calls = 0

    @property
    def state(self):  # noqa: ANN201
        return "failed"

    @property
    def is_operational(self) -> bool:
        return False

    def connect(self) -> bool:
        self.connect_calls += 1
        raise SessionAuthError("account auth rejected (AUTH_EXPIRED)")

    def disconnect(self) -> None:
        return None


def wait_until(predicate, timeout: float = 5.0, msg: str = "condition not met") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(msg)


# ── Static enforcement: no direct-connect path in the consumer surface ──────


PACKAGE_DIR = (
    Path(__file__).resolve().parents[3]
    / "src" / "forex_bot" / "ctrader_broker"
)
#: Modules allowed to import the adapter stack (broker-side composition).
ADAPTER_ALLOWED = {"session_owner.py", "service.py"}


def _imports_of(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                found.add(node.module)
            for alias in node.names:
                if node.level > 0:  # relative import
                    found.add(f".{alias.name}")
    return found


def test_client_module_has_no_direct_connect_path() -> None:
    client_src = (PACKAGE_DIR / "client.py").read_text()
    imported = _imports_of(PACKAGE_DIR / "client.py")
    # No adapter-stack import, no internet sockets — the consumer surface
    # physically cannot open its own cTrader session.
    assert not any(name.startswith("adapters") for name in imported), imported
    allowed_local = {
        "ctrader_broker",
        "ctrader_broker.protocol",
        "ctrader_broker.errors",
        "ctrader_broker.config",
    }
    for name in imported:
        if name.startswith("ctrader_broker"):
            assert name in allowed_local, f"client.py imports {name}"
    assert "AF_INET" not in client_src
    assert "create_connection" not in client_src
    assert "demo.ctraderapi.com" not in client_src  # no host knowledge


def test_adapter_imports_confined_to_composition_modules() -> None:
    """Only session_owner.py / service.py may import the adapter stack."""
    for py_file in PACKAGE_DIR.glob("*.py"):
        imported = _imports_of(py_file)
        adapter_hits = {name for name in imported if name.startswith("adapters")}
        if py_file.name in ADAPTER_ALLOWED:
            continue
        assert not adapter_hits, f"{py_file.name} imports adapter stack: {adapter_hits}"


def test_no_internet_sockets_anywhere_in_package() -> None:
    """AF_INET (internet socket) must not appear in any broker module —
    unix-socket IPC is the only wire the broker speaks."""
    for py_file in PACKAGE_DIR.glob("*.py"):
        src = py_file.read_text()
        assert "AF_INET" not in src, f"{py_file.name} opens internet sockets"
