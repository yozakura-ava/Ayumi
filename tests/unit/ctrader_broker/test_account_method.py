"""Card 165cc82f — broker IPC ``account`` (trader snapshot) method.

Pins the CB1 surface extension end-to-end at unit level:

* protocol: ``account`` is a legal METHODS entry (parse_request accepts it).
* session_owner: ``dispatch('account')`` → ``account_snapshot`` returns the
  balance payload for a mocked OWNED session; E_NOT_CONNECTED fail-closed
  when the session is down or the wire query fails; no fabricated fields.
* client: ``account()`` sends the ``account`` method over the unix socket
  (against a stub broker — never the live broker, never cTrader directly).

RULE #1 honored: the only "session" here is an in-process fake.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from adapters.ctrader.account_state import BalanceQueryError
from adapters.ctrader.protocols import SessionState
from ctrader_broker import protocol
from ctrader_broker.client import BrokerClient
from ctrader_broker.config import BrokerConfig
from ctrader_broker.errors import BrokerNotConnectedError, BrokerProtocolError
from ctrader_broker.session_owner import BrokerSessionOwner

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)

# ── Fakes (mirrors test_session_owner.py, trimmed to what this card needs) ──


class FakeSession:
    """Programmable stand-in for cTraderSession."""

    def __init__(self) -> None:
        self._state = SessionState.DISCONNECTED
        self.connect_calls = 0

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
        self._state = SessionState.DISCONNECTED


def make_owner(
    tmp_path: Path,
    session: FakeSession,
    *,
    balance_fn=None,
) -> BrokerSessionOwner:
    config = BrokerConfig(
        root=tmp_path,
        token_check_interval_s=3600.0,
        watch_interval_s=0.05,
        reconnect_base_s=0.05,
        reconnect_cap_s=0.2,
    )
    store = MagicMock()
    store.get.return_value = SimpleNamespace(
        client_id="c", client_secret="s",
        access_token="t", refresh_token="r",
        account_id=ACCT_SLOT_A, trader_login=ACCT_SLOT_A, expires_at=None,
    )
    lifecycle = MagicMock()
    lifecycle.expires_at = datetime.now(timezone.utc)
    lifecycle.ensure_valid.return_value = "t"
    return BrokerSessionOwner(
        config,
        session_factory=lambda: session,
        credential_store=store,
        token_lifecycle=lifecycle,
        balance_fn=balance_fn,
        halt_cb=None,
    )


def drive(owner: BrokerSessionOwner, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        owner.fire_due()
        if owner.stop_requested:
            return
        time.sleep(0.01)


# ── Protocol surface ────────────────────────────────────────────────────────


def test_account_in_protocol_methods() -> None:
    assert "account" in protocol.METHODS
    # parse_request must accept the method (no E_UNKNOWN_METHOD violation).
    method, params, _req_id = protocol.parse_request(
        protocol.encode_request("account", {})
    )
    assert method == "account"
    assert params == {}


# ── session_owner: dispatch('account') payload + fail-closed ────────────────


def test_dispatch_account_returns_balance_payload(tmp_path) -> None:
    balance_fn = lambda session, account_id, timeout=8.0: Decimal("10000.00")  # noqa: E731
    owner = make_owner(tmp_path, FakeSession(), balance_fn=balance_fn)
    owner.start()
    drive(owner, 0.5)
    payload = owner.build_dispatcher()("account", {})
    # EXACT key set — no fabricated fields beyond the contract.
    assert set(payload.keys()) == {
        "account_id", "balance", "currency", "session_state", "as_of",
    }
    assert payload["account_id"] == ACCT_SLOT_A
    assert payload["balance"] == 10000.0  # Decimal → float, JSON-safe
    assert payload["currency"] is None  # not on the get_balance wire path
    assert payload["session_state"] == "connected"
    # as_of is a real ISO-8601 UTC instant, not a placeholder.
    as_of = datetime.fromisoformat(payload["as_of"])
    assert as_of.tzinfo is not None


def test_dispatch_account_fail_closed_when_session_down(tmp_path) -> None:
    # Never started: session is DISCONNECTED → connected=False.
    owner = make_owner(tmp_path, FakeSession(), balance_fn=lambda *a, **k: Decimal("1"))
    dispatcher = owner.build_dispatcher()
    with pytest.raises(BrokerNotConnectedError):
        dispatcher("account", {})


def test_dispatch_account_balance_none_when_wire_answers_empty(tmp_path) -> None:
    # get_balance contract: timeout → None. Honest null, never 0/never error.
    balance_fn = lambda session, account_id, timeout=8.0: None  # noqa: E731
    owner = make_owner(tmp_path, FakeSession(), balance_fn=balance_fn)
    owner.start()
    drive(owner, 0.5)
    payload = owner.build_dispatcher()("account", {})
    assert payload["balance"] is None


def test_dispatch_account_query_error_is_transient_not_connected(tmp_path) -> None:
    def balance_fn(session, account_id, timeout=8.0):
        raise BalanceQueryError("ProtoOATraderRes missing 'trader' field")

    owner = make_owner(tmp_path, FakeSession(), balance_fn=balance_fn)
    owner.start()
    drive(owner, 0.5)
    with pytest.raises(BrokerNotConnectedError, match="account query failed"):
        owner.build_dispatcher()("account", {})


def test_dispatch_account_passes_timeout_to_balance_fn(tmp_path) -> None:
    captured: dict = {}

    def balance_fn(session, account_id, timeout=8.0):
        captured["timeout"] = timeout
        return Decimal("500.00")

    owner = make_owner(tmp_path, FakeSession(), balance_fn=balance_fn)
    owner.start()
    drive(owner, 0.5)
    dispatch = owner.build_dispatcher()
    dispatch("account", {"timeout": 2.5})
    assert captured["timeout"] == 2.5
    dispatch("account", {})
    assert captured["timeout"] == 8.0  # module default mirrors positions_timeout_s


# ── client.account() over a stub unix socket (never the live broker) ────────


class _StubBroker:
    """One-shot unix-socket broker stub; answers canned results per method."""

    def __init__(
        self,
        sock_path: Path,
        results: dict[str, dict],
        errors: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        self.seen_methods: list[str] = []
        self._errors = errors or {}
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(sock_path))
        self._srv.listen(4)
        self._srv.settimeout(0.25)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, args=(results,), daemon=True)
        self._thread.start()

    def _serve(self, results: dict[str, dict]) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(2)
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                method = str(req.get("method"))
                self.seen_methods.append(method)
                if method in self._errors:
                    code, message = self._errors[method]
                    frame = {"v": 1, "id": req.get("id", "c1"),
                             "ok": False, "error": {"code": code, "message": message}}
                else:
                    frame = {"v": 1, "id": req.get("id", "c1"), "ok": True,
                             "result": results.get(method, {})}
                conn.sendall((json.dumps(frame) + "\n").encode("utf-8"))

    def close(self) -> None:
        self._stop.set()
        self._srv.close()
        self._thread.join(timeout=2)


def test_client_account_sends_account_method(tmp_path) -> None:
    results = {"account": {"account_id": ACCT_SLOT_A, "balance": 10000.0}}
    stub = _StubBroker(tmp_path / "broker.sock", results)
    try:
        client = BrokerClient(tmp_path / "broker.sock")
        payload = client.account()
    finally:
        stub.close()
    assert stub.seen_methods == ["account"]
    assert payload == results["account"]


def test_client_account_timeout_s_narrows_budget_and_restores(tmp_path) -> None:
    stub = _StubBroker(tmp_path / "broker.sock", {"account": {"balance": 1.0}})
    try:
        client = BrokerClient(tmp_path / "broker.sock")
        client.account(timeout_s=0.5)
        # The per-call budget must not leak into the client's default.
        assert client._timeout == protocol.DEFAULT_CLIENT_TIMEOUT_S
    finally:
        stub.close()


def test_client_account_wire_error_carries_e_not_connected(tmp_path) -> None:
    stub = _StubBroker(
        tmp_path / "broker.sock",
        {},
        errors={"account": (
            "E_NOT_CONNECTED",
            "session not operational — no account snapshot served (fail-closed)",
        )},
    )
    try:
        client = BrokerClient(tmp_path / "broker.sock")
        with pytest.raises(BrokerProtocolError) as excinfo:
            client.account()
        assert excinfo.value.error_code == "E_NOT_CONNECTED"
    finally:
        stub.close()
