"""CB1 session-owner lifecycle tests — AC-1, AC-4, AC-5 + fail-closed positions.

All adapter interactions use fakes (no network, no Twisted reactor). The
AC-4 test uses the REAL CredentialStore + TokenLifecycle with the OAuth HTTP
layer mocked, proving refresh writes go ONLY to the canonical store.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from adapters.ctrader.protocols import SessionState
from adapters.ctrader.session import SessionAuthError
from ctrader_broker.config import BrokerConfig
from ctrader_broker.errors import BrokerNotConnectedError
from ctrader_broker.session_owner import BrokerSessionOwner

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)

# ── Fakes ──────────────────────────────────────────────────────────────────


class FakeSession:
    """Programmable stand-in for cTraderSession."""

    def __init__(self, *, always_fail_exc: Exception | None = None) -> None:
        self._state = SessionState.DISCONNECTED
        self.connect_calls = 0
        #: When True, every connect() raises (simulates a sustained outage);
        #: the test clears it to let recovery proceed (AC-5 gating).
        self.gate_connect = False
        self.always_fail_exc = always_fail_exc
        self.disconnects = 0

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def is_operational(self) -> bool:
        return self._state in (SessionState.CONNECTED, SessionState.SUBSCRIBED)

    def connect(self) -> bool:
        self.connect_calls += 1
        if self.always_fail_exc is not None:
            raise self.always_fail_exc
        if self.gate_connect:
            raise ConnectionError("simulated network drop (gated)")
        self._state = SessionState.CONNECTED
        return True

    def disconnect(self) -> None:
        self.disconnects += 1
        self._state = SessionState.DISCONNECTED


def make_env_file(root: Path, *, expires_at: datetime) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".env").write_text(
        "\n".join(
            [
                "CTRADER_OPENAPI_CLIENT_ID=test_client",
                "CTRADER_OPENAPI_CLIENT_SECRET=test_secret",
                "CTRADER_OPENAPI_ACCESS_TOKEN=old_access_token",
                "CTRADER_OPENAPI_REFRESH_TOKEN=old_refresh_token",
                f"CTRADER_OPENAPI_ACCOUNT_ID={ACCT_SLOT_A}",
                f"CTRADER_OPENAPI_TRADER_LOGIN={ACCT_SLOT_A}",
                f"CTRADER_OPENAPI_TOKEN_EXPIRES_AT={expires_at.isoformat()}",
                "OTHER_KEY=keep-me",
            ]
        )
        + "\n"
    )


def make_owner(
    tmp_path: Path,
    session: FakeSession,
    *,
    store: MagicMock | None = None,
    lifecycle: MagicMock | None = None,
    token_check_interval_s: float = 3600.0,
    watch_interval_s: float = 0.05,
    halt_codes: list | None = None,
    positions_fn=None,
) -> BrokerSessionOwner:
    config = BrokerConfig(
        root=tmp_path,
        token_check_interval_s=token_check_interval_s,
        watch_interval_s=watch_interval_s,
        reconnect_base_s=0.05,
        reconnect_cap_s=0.2,
    )
    if store is None:
        store = MagicMock()
        store.get.return_value = SimpleNamespace(
            client_id="c", client_secret="s",
            access_token="t", refresh_token="r",
            account_id=ACCT_SLOT_A, trader_login=ACCT_SLOT_A, expires_at=None,
        )
    if lifecycle is None:
        lifecycle = MagicMock()
        lifecycle.expires_at = datetime.now(timezone.utc) + timedelta(days=20)
        lifecycle.ensure_valid.return_value = "t"
    return BrokerSessionOwner(
        config,
        session_factory=lambda: session,
        credential_store=store,
        token_lifecycle=lifecycle,
        positions_fn=positions_fn,
        halt_cb=(lambda code: halt_codes.append(code)) if halt_codes is not None else None,
    )


def drive(owner: BrokerSessionOwner, seconds: float) -> None:
    """Pump the supervisor loop for a wall-clock budget."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        owner.fire_due()
        if owner.stop_requested:
            return
        time.sleep(0.01)


def drive_until(owner: BrokerSessionOwner, predicate, timeout: float = 5.0, msg: str = "condition not met") -> None:
    """Pump the supervisor loop until predicate() is true (or timeout)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        owner.fire_due()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(msg)


def wait_until(predicate, timeout: float = 5.0, msg: str = "condition not met"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(msg)


# ── AC-1: status reports connected + TTL ────────────────────────────────────


def test_ac1_status_connected_with_token_ttl(tmp_path) -> None:
    session = FakeSession()
    lifecycle = MagicMock()
    expires = datetime.now(timezone.utc) + timedelta(days=20)
    lifecycle.expires_at = expires
    owner = make_owner(tmp_path, session, lifecycle=lifecycle)
    owner.start()
    drive(owner, 0.5)
    status = owner.status_snapshot()
    assert status["connected"] is True
    assert status["session_state"] == "connected"
    assert status["account_id"] == ACCT_SLOT_A
    assert status["token"]["ttl_s"] is not None
    assert 19 * 86400 < status["token"]["ttl_s"] <= 20 * 86400
    assert status["token"]["expires_at"] == expires.isoformat()
    assert status["reconnect"]["attempt"] == 0


def test_ac1_health_snapshot_healthy_when_connected(tmp_path) -> None:
    owner = make_owner(tmp_path, FakeSession())
    owner.start()
    drive(owner, 0.5)
    health = owner.health_snapshot()
    assert health["healthy"] is True
    assert health["checks"]["session"] is True
    assert health["checks"]["token"] is True
    assert health["connection_manager"]["market_data"] == "authenticated"


# ── AC-5: restart w/ backoff survives simulated network drop ────────────────


def test_ac5_network_drop_recovered_with_backoff(tmp_path) -> None:
    session = FakeSession()
    owner = make_owner(tmp_path, session)
    owner.start()
    drive(owner, 0.5)
    assert owner.connected is True

    # Simulate the drop: session falls to RECONNECTING, connects gated OFF.
    session._state = SessionState.RECONNECTING
    session.gate_connect = True
    drive_until(
        owner,
        lambda: owner.status_snapshot()["reconnect"]["attempt"] >= 1,
        msg="drop not detected by watch job",
    )
    status_mid = owner.status_snapshot()
    assert status_mid["reconnect"]["last_drop_at"] is not None
    assert status_mid["reconnect"]["last_error_code"] == "CONNECTION_LOST"
    assert status_mid["connected"] is False
    assert status_mid["reconnect"]["last_backoff_s"] is not None

    # Open the gate: backoff retries recover the session.
    session.gate_connect = False
    drive_until(owner, lambda: owner.connected is True, msg="no recovery after drop")
    status_after = owner.status_snapshot()
    assert status_after["connected"] is True
    assert status_after["reconnect"]["attempt"] == 0
    assert len(status_after["reconnect"]["recent_drops"]) == 1
    assert session.connect_calls >= 2


def test_ac5_backoff_is_recorded_between_attempts(tmp_path) -> None:
    session = FakeSession()
    session.gate_connect = True
    owner = make_owner(tmp_path, session)
    owner.start()
    drive_until(
        owner,
        lambda: owner.status_snapshot()["reconnect"]["last_backoff_s"] is not None,
        msg="no backoff recorded after failed attempt",
    )
    assert owner.status_snapshot()["reconnect"]["attempt"] >= 1
    session.gate_connect = False
    drive_until(owner, lambda: owner.connected, msg="no recovery")
    assert owner.connected


# ── TIER_3B → loud halt (exit 2) ────────────────────────────────────────────


def test_auth_failure_halts_loud_exit_2(tmp_path) -> None:
    halt_codes: list[int] = []
    session = FakeSession(always_fail_exc=SessionAuthError("account auth rejected"))
    owner = make_owner(tmp_path, session, halt_codes=halt_codes)
    owner.start()
    drive(owner, 1.0)
    assert halt_codes == [2]
    assert owner.stop_requested is True
    # No silent retry loop: at most the initial attempt + maybe one.
    assert session.connect_calls <= 2


# ── Positions: fail-closed + Decimal-safe serialization ─────────────────────


def test_positions_fail_closed_when_session_down(tmp_path) -> None:
    owner = make_owner(tmp_path, FakeSession())
    dispatcher = owner.build_dispatcher()
    with pytest.raises(BrokerNotConnectedError):
        dispatcher("positions", {})


def test_submit_order_close_requires_positive_volume(tmp_path) -> None:
    """Card 0b27abc1: IPC-edge close validation — position_id AND an
    explicit positive volume_lots are E_BAD_REQUEST (never the silent
    0.01 partial-close default)."""
    from ctrader_broker.errors import BrokerBadRequestError

    owner = make_owner(tmp_path, FakeSession())
    owner._hub = object()  # hub-wired seam: shape validation runs first
    dispatcher = owner.build_dispatcher()
    for bad_params in (
        {"action": "close", "position_id": 777},                        # volume missing
        {"action": "close", "position_id": 777, "volume_lots": 0},      # zero
        {"action": "close", "position_id": 777, "volume_lots": -0.01},  # negative
        {"action": "close", "position_id": 777, "volume_lots": "0.01"},  # non-numeric
        {"action": "close", "position_id": 777, "volume_lots": True},   # bool
        {"action": "close", "volume_lots": 0.01},                       # position_id missing
        {"action": "close", "position_id": 0, "volume_lots": 0.01},    # pid <= 0
        {"action": "close", "position_id": True, "volume_lots": 0.01},  # bool pid
    ):
        with pytest.raises(BrokerBadRequestError):
            dispatcher("send-order", bad_params)


def test_positions_serialization_when_connected(tmp_path) -> None:
    row = SimpleNamespace(
        position_id="123456",
        symbol="EURUSD",
        side="BUY",
        volume_lots=Decimal("0.10"),
        entry_price=Decimal("1.08123"),
        sl=None,
        tp=Decimal("1.09"),
        open_time=None,
        unrealized_pnl=Decimal("12.34"),
    )
    positions_fn = lambda session, account_id, timeout=8.0: [row]  # noqa: E731
    owner = make_owner(tmp_path, FakeSession(), positions_fn=positions_fn)
    owner.start()
    drive(owner, 0.5)
    payload = owner.build_dispatcher()("positions", {})
    assert payload["count"] == 1
    pos = payload["positions"][0]
    assert pos["symbol"] == "EURUSD"
    assert pos["volume_lots"] == "0.10"  # Decimal → string (JSON-safe)
    assert pos["entry_price"] == "1.08123"
    assert pos["sl"] is None
    assert pos["open_time"] is None


# ── AC-4: token refresh writes ONLY to the canonical store ──────────────────


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_ac4_refresh_writes_only_canonical_store(tmp_path, monkeypatch) -> None:
    root = tmp_path / "canonical"
    expires_soon = datetime.now(timezone.utc) + timedelta(days=2)  # inside 5d buffer
    make_env_file(root, expires_at=expires_soon)
    monkeypatch.setenv("AYUMI_TOKEN_LOCK_FILE", str(root / "data" / ".token_refresh.lock"))

    from adapters.ctrader.credential_store import CredentialStore
    from adapters.ctrader.token_lifecycle import TokenLifecycle

    store = CredentialStore(env_path=root / ".env")
    lifecycle = TokenLifecycle(store)
    config = BrokerConfig(root=root, token_check_interval_s=0.05, watch_interval_s=10.0)
    owner = BrokerSessionOwner(
        config,
        session_factory=lambda: FakeSession(),
        credential_store=store,
        token_lifecycle=lifecycle,
    )
    before = _snapshot_tree(root)
    assert len(before) == 1  # only .env

    # Sanctioned refresh artifacts: the store itself (.env), its own managed
    # backup (CredentialStore with_suffix naming), and the cross-process
    # fcntl lock file. NO second credential file (e.g. token_state.json).
    sanctioned = {".env", ".env.env.token_backup", "data/.token_refresh.lock"}

    with patch("adapters.ctrader.token_lifecycle.requests") as mock_req:
        mock_req.post.return_value = MagicMock(
            status_code=200,
            text="ok",
            json=lambda: {
                "access_token": "fresh_access_token",
                "refresh_token": "fresh_refresh_token",
                "expires_in": 30 * 86400,
            },
        )
        # Validation call + real class needed for `except requests.RequestException`.
        mock_req.get.return_value = MagicMock(status_code=200, text='{"ok": true}')
        mock_req.RequestException = Exception
        owner.start()
        drive_until(
            owner,
            lambda: owner.status_snapshot()["token"]["refresh_count"] == 1,
            msg="refresh did not happen",
        )

    after = _snapshot_tree(root)
    changed_or_new = {k for k in after if before.get(k) != after[k]}
    assert changed_or_new <= sanctioned, changed_or_new
    assert ".env" in changed_or_new

    env_text = (root / ".env").read_text()
    assert "CTRADER_OPENAPI_ACCESS_TOKEN=fresh_access_token" in env_text
    assert "CTRADER_OPENAPI_REFRESH_TOKEN=fresh_refresh_token" in env_text
    assert "OTHER_KEY=keep-me" in env_text  # unrelated keys preserved
    new_expires = store.get().expires_at
    assert new_expires is not None and new_expires > datetime.now(timezone.utc) + timedelta(
        days=29
    )
    assert os.environ.get("AYUMI_TOKEN_LOCK_FILE") == str(root / "data" / ".token_refresh.lock")


def test_ac4_no_refresh_while_ttl_above_buffer(tmp_path, monkeypatch) -> None:
    root = tmp_path / "canonical"
    expires_far = datetime.now(timezone.utc) + timedelta(days=20)  # outside 5d buffer
    make_env_file(root, expires_at=expires_far)
    monkeypatch.setenv("AYUMI_TOKEN_LOCK_FILE", str(root / "data" / ".token_refresh.lock"))

    from adapters.ctrader.credential_store import CredentialStore
    from adapters.ctrader.token_lifecycle import TokenLifecycle

    store = CredentialStore(env_path=root / ".env")
    lifecycle = TokenLifecycle(store)
    config = BrokerConfig(root=root, token_check_interval_s=0.05, watch_interval_s=10.0)
    owner = BrokerSessionOwner(
        config,
        session_factory=lambda: FakeSession(),
        credential_store=store,
        token_lifecycle=lifecycle,
    )
    before = (root / ".env").read_bytes()
    owner.start()
    drive(owner, 0.5)
    assert owner.status_snapshot()["token"]["refresh_count"] == 0
    assert (root / ".env").read_bytes() == before  # untouched


# ── Card b761beaf rin-r1 LOW-2: order-event payload fidelity ────────────────


def _owner_with_captured_hub():
    """Bare owner instance: only _hub + a capturing _enqueue_event are
    needed for the emit_order_* payload-building logic. Card adeb77e3:
    emit payloads carry the additive account_id, so the bare instance
    carries a deterministic account id."""
    owner = BrokerSessionOwner.__new__(BrokerSessionOwner)
    owner._hub = MagicMock()
    owner._account_id = ACCT_SLOT_A
    captured: list = []
    owner._enqueue_event = captured.append  # type: ignore[method-assign]
    return owner, owner._hub, captured


def test_emit_order_rejected_prefers_order_reason_over_proto_dump() -> None:
    """The broker wires SessionOrderApi.on_order_rejected straight to
    emit_order_rejected. The order namespace now carries the
    errorCode+description reason — it must win over the raw proto
    payload argument (str(proto) is a verbose dump, not a reason)."""
    owner, hub, captured = _owner_with_captured_hub()
    order = SimpleNamespace(
        order_id="bk-abc", position_id=None, filled_price=None,
        status="rejected", reason="TRADING_BAD_STOPS: New SL for SELL...",
    )
    proto_payload = SimpleNamespace(orderId=900001, errorCode="TRADING_BAD_STOPS")

    owner.emit_order_rejected(order, proto_payload)
    assert captured, "emit never enqueued"
    captured[0]()  # run the deferred fan-out closure

    hub.emit_order_event.assert_called_once_with(
        "bk-abc", "rejected",
        {"status": "rejected", "reason": "TRADING_BAD_STOPS: New SL for SELL...",
         "account_id": ACCT_SLOT_A},
        account_id=ACCT_SLOT_A,
    )


def test_emit_order_filled_carries_status_from_namespace() -> None:
    """Filled payload status comes from the order namespace ('filled') —
    it was always '' before SessionOrderApi set the field."""
    owner, hub, captured = _owner_with_captured_hub()
    order = SimpleNamespace(
        order_id="bk-def", position_id=777, filled_price=1.08551,
        status="filled", reason="",
    )
    owner.emit_order_filled(order, SimpleNamespace(orderId=1))
    assert captured, "emit never enqueued"
    captured[0]()

    hub.emit_order_event.assert_called_once_with(
        "bk-def", "filled",
        {"status": "filled", "position_id": 777, "filled_price": 1.08551,
         "account_id": ACCT_SLOT_A},
        account_id=ACCT_SLOT_A,
    )
