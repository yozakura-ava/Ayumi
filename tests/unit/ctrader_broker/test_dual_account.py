"""Card adeb77e3: dual-account broker — per-account store registry (M1).
Covers the config-layer registry (AYUMI_CTRADER_ACCOUNT_STORES parsing,
KEY=value + JSON store parsing, fail-closed refusals), the
KeyValueCredentialStore composition (duck-typed CredentialStore contract),
duplicate-account refusal, and the shared-token boot warning.
No network, no adapter stack connections: credential stores are real files
under tmp_path with synthetic (obviously fake) token material.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from ctrader_broker.config import (
    ACCOUNT_STORES_ENV,
    account_store_names,
    load_account_store,
    parse_account_store_file,
)

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_C = int(SYNTHETIC_ACCOUNT_C)  # fake test id (card 62fd6b7c namespace)

ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)
from ctrader_broker.errors import BrokerError
from ctrader_broker.service import (

    AccountBinding,
    Components,
    KeyValueCredentialStore,
    ROLE_SECONDARY,
    build_components,
    build_extra_accounts,
    validate_account_registry,
    warn_shared_tokens,
)

PRIMARY_ID = ACCT_SLOT_A
SECONDARY_ID = ACCT_SLOT_C


# ── Helpers ────────────────────────────────────────────────────────────────


def write_kv_store(
    path: Path,
    *,
    account_id: int = SECONDARY_ID,
    access_token: str = "ftmo-access-synthetic",
    refresh_token: str = "ftmo-refresh-synthetic",
    client_id: str = "ftmo-client-synthetic",
    client_secret: str = "ftmo-secret-synthetic",
    mode: int = 0o600,
    extra_lines: tuple[str, ...] = (),
) -> Path:
    lines = [
        "# synthetic test store — no real credential material",
        "",
        f"FTMO_CTRADER_CLIENT_ID={client_id}",
        f"FTMO_CTRADER_CLIENT_SECRET={client_secret}",
        f"FTMO_CTRADER_ACCESS_TOKEN={access_token}",
        f"FTMO_CTRADER_REFRESH_TOKEN={refresh_token}",
        f"FTMO_CTRADER_ACCOUNT_ID={account_id}",
        *extra_lines,
    ]
    path.write_text("\n".join(lines) + "\n")
    os.chmod(path, mode)
    return path


def write_json_store(path: Path, payload: dict, *, mode: int = 0o600) -> Path:
    import json

    path.write_text(json.dumps(payload))
    os.chmod(path, mode)
    return path


def make_primary_store(*, account_id: int = PRIMARY_ID, access_token: str = "primary-access-synthetic") -> MagicMock:
    store = MagicMock()
    store.get.return_value = SimpleNamespace(
        client_id="c", client_secret="s",
        access_token=access_token, refresh_token="r",
        account_id=account_id, trader_login=account_id, expires_at=None,
    )
    return store


def make_config(tmp_path: Path):
    from ctrader_broker.config import BrokerConfig

    return BrokerConfig(
        root=tmp_path,
        watch_interval_s=3600.0,
        token_check_interval_s=3600.0,
    )


# ── AYUMI_CTRADER_ACCOUNT_STORES parsing ───────────────────────────────────


def test_account_store_names_empty_when_unset(monkeypatch) -> None:
    monkeypatch.delenv(ACCOUNT_STORES_ENV, raising=False)
    assert account_store_names() == ()


def test_account_store_names_comma_colon_and_dedupe(monkeypatch) -> None:
    monkeypatch.setenv(ACCOUNT_STORES_ENV, " .credentials.ftmo , : .extra.store ,.credentials.ftmo ,")
    assert account_store_names() == (".credentials.ftmo", ".extra.store")


def test_account_store_names_blank_env(monkeypatch) -> None:
    monkeypatch.setenv(ACCOUNT_STORES_ENV, "  ")
    assert account_store_names() == ()


# ── KEY=value store parsing (load_ftmo_credentials contract mirror) ────────


def test_kv_store_parses_entry(tmp_path) -> None:
    path = write_kv_store(tmp_path / ".credentials.ftmo")
    entry = parse_account_store_file(path)
    assert entry.account_id == SECONDARY_ID
    assert entry.fmt == "keyvalue"
    assert entry.name == ".credentials.ftmo"
    assert entry.access_token == "ftmo-access-synthetic"
    assert entry.refresh_token == "ftmo-refresh-synthetic"
    assert entry.client_id == "ftmo-client-synthetic"
    assert entry.client_secret == "ftmo-secret-synthetic"


def test_kv_store_mode_refusal(tmp_path) -> None:
    path = write_kv_store(tmp_path / ".credentials.ftmo", mode=0o644)
    with pytest.raises(PermissionError, match="0o644"):
        parse_account_store_file(path)


def test_kv_store_missing_file_refusal(tmp_path) -> None:
    with pytest.raises(FileNotFoundError):
        parse_account_store_file(tmp_path / "absent.store")


def test_kv_store_unknown_key_refusal_does_not_echo_values(tmp_path) -> None:
    path = write_kv_store(
        tmp_path / ".credentials.ftmo", extra_lines=("NOT_A_KEY=secret-ish-value",)
    )
    with pytest.raises(ValueError, match="unknown key") as excinfo:
        parse_account_store_file(path)
    assert "secret-ish-value" not in str(excinfo.value)


def test_kv_store_duplicate_key_refusal(tmp_path) -> None:
    path = write_kv_store(
        tmp_path / ".credentials.ftmo",
        extra_lines=("FTMO_CTRADER_ACCOUNT_ID=123",),
    )
    with pytest.raises(ValueError, match="duplicate key"):
        parse_account_store_file(path)


def test_kv_store_missing_required_key_refusal(tmp_path) -> None:
    path = tmp_path / ".credentials.ftmo"
    path.write_text(
        "FTMO_CTRADER_CLIENT_ID=c\nFTMO_CTRADER_ACCESS_TOKEN=a\n"
        "FTMO_CTRADER_ACCOUNT_ID=1\n"
    )
    os.chmod(path, 0o600)
    with pytest.raises(ValueError, match="missing required key"):
        parse_account_store_file(path)


def test_kv_store_malformed_line_refusal(tmp_path) -> None:
    path = tmp_path / ".credentials.ftmo"
    path.write_text("JUST_TEXT_NO_EQUALS\n")
    os.chmod(path, 0o600)
    with pytest.raises(ValueError, match="malformed entry"):
        parse_account_store_file(path)


def test_kv_store_padded_secret_survives_first_equals_split(tmp_path) -> None:
    path = write_kv_store(
        tmp_path / ".credentials.ftmo", refresh_token="abc==padding"
    )
    entry = parse_account_store_file(path)
    assert entry.refresh_token == "abc==padding"


# ── Canonical JSON store parsing ───────────────────────────────────────────


def test_json_store_parses_entry(tmp_path) -> None:
    path = write_json_store(
        tmp_path / ".credentials.copy",
        {
            "version": 1,
            "client_id": "cid",
            "client_secret": "sec",
            "access_token": "json-access-synthetic",
            "refresh_token": "json-refresh-synthetic",
            "account_id": SECONDARY_ID,
            "trader_login": SECONDARY_ID,
        },
    )
    entry = parse_account_store_file(path)
    assert entry.account_id == SECONDARY_ID
    assert entry.fmt == "json"
    assert entry.access_token == "json-access-synthetic"


def test_json_store_without_account_id_refusal(tmp_path) -> None:
    path = write_json_store(tmp_path / ".credentials.bad", {"version": 1})
    with pytest.raises(ValueError, match="account_id"):
        parse_account_store_file(path)


def test_json_store_mode_refusal(tmp_path) -> None:
    path = write_json_store(tmp_path / ".credentials.bad", {"account_id": 1}, mode=0o664)
    with pytest.raises(PermissionError):
        parse_account_store_file(path)


# ── load_account_store: filename anchoring ─────────────────────────────────


def test_load_account_store_resolves_under_root_data(tmp_path) -> None:
    (tmp_path / "data").mkdir()
    write_kv_store(tmp_path / "data" / ".credentials.ftmo")
    entry = load_account_store(tmp_path, ".credentials.ftmo")
    assert entry.account_id == SECONDARY_ID


def test_load_account_store_refuses_path_traversal(tmp_path) -> None:
    for bad in ("../escape", "sub/dir.store", "..\\win", "..", "."):
        with pytest.raises(ValueError, match="plain filename"):
            load_account_store(tmp_path, bad)


# ── KeyValueCredentialStore (duck-typed CredentialStore) ───────────────────


def test_kv_credential_store_get_contract(tmp_path) -> None:
    path = write_kv_store(tmp_path / ".credentials.ftmo")
    store = KeyValueCredentialStore(path)
    creds = store.get()
    assert creds.account_id == SECONDARY_ID
    assert creds.access_token == "ftmo-access-synthetic"
    assert creds.client_id == "ftmo-client-synthetic"
    assert creds.client_secret == "ftmo-secret-synthetic"
    assert creds.trader_login == SECONDARY_ID
    assert creds.expires_at is None  # no contract key — never fabricated
    # Repeated get() reflects external edits (runtime truth, no stale cache).
    write_kv_store(path, account_id=SECONDARY_ID + 1)
    assert store.get().account_id == SECONDARY_ID + 1


def test_kv_credential_store_update_tokens_atomic_roundtrip(tmp_path) -> None:
    path = write_kv_store(tmp_path / ".credentials.ftmo")
    store = KeyValueCredentialStore(path)
    store.update_tokens("rotated-access-synthetic", "rotated-refresh-synthetic", None)
    # No temp residue.
    assert not (tmp_path / ".credentials.ftmo.broker-tmp").exists()
    # Mode stays 0600 after rewrite.
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # Rotation visible; non-token lines (comments, other keys, order) kept.
    text = path.read_text()
    assert "FTMO_CTRADER_ACCESS_TOKEN=rotated-access-synthetic" in text
    assert "FTMO_CTRADER_REFRESH_TOKEN=rotated-refresh-synthetic" in text
    assert "FTMO_CTRADER_CLIENT_ID=ftmo-client-synthetic" in text
    assert "# synthetic test store" in text
    assert text.index("FTMO_CTRADER_CLIENT_ID=") < text.index("FTMO_CTRADER_ACCOUNT_ID=")
    assert store.get().access_token == "rotated-access-synthetic"


# ── build_extra_accounts / registry validation / shared-token warning ──────


def test_build_extra_accounts_empty_when_env_unset(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv(ACCOUNT_STORES_ENV, raising=False)
    config = make_config(tmp_path)
    assert build_extra_accounts(config, primary_store=make_primary_store()) == ()


def test_build_extra_accounts_independent_bindings(tmp_path, monkeypatch) -> None:
    (tmp_path / "data").mkdir()
    write_kv_store(tmp_path / "data" / ".credentials.ftmo")
    monkeypatch.setenv(ACCOUNT_STORES_ENV, ".credentials.ftmo")
    config = make_config(tmp_path)
    primary_store = make_primary_store()
    bindings = build_extra_accounts(config, primary_store=primary_store)
    assert len(bindings) == 1
    binding = bindings[0]
    assert isinstance(binding, AccountBinding)
    assert binding.account_id == SECONDARY_ID
    assert binding.role == ROLE_SECONDARY
    assert binding.store_name == ".credentials.ftmo"
    assert binding.credential_store is not primary_store
    assert binding.credential_store.get().account_id == SECONDARY_ID
    # Independent per-account instances (design decision 3).
    assert binding.token_lifecycle is not None
    assert binding.feed_source is not None
    assert callable(binding.session_factory)


def test_components_account_bindings_primary_plus_extras(tmp_path, monkeypatch) -> None:
    (tmp_path / "data").mkdir()
    write_kv_store(tmp_path / "data" / ".credentials.ftmo")
    monkeypatch.setenv(ACCOUNT_STORES_ENV, ".credentials.ftmo")
    config = make_config(tmp_path)
    primary_store = make_primary_store()
    lifecycle = MagicMock()
    comps = Components(
        credential_store=primary_store,
        token_lifecycle=lifecycle,
        session_factory=MagicMock,
        account_id_hint=PRIMARY_ID,
        extra_accounts=build_extra_accounts(config, primary_store=primary_store),
    )
    bindings = comps.account_bindings
    assert [b.account_id for b in bindings] == [PRIMARY_ID, SECONDARY_ID]
    assert bindings[0].role == "primary"
    assert bindings[0].store_name is None
    assert bindings[1].role == "secondary"


def test_validate_account_registry_duplicate_refuses_loud() -> None:
    def binding(account_id: int, name: str | None) -> AccountBinding:
        return AccountBinding(
            account_id=account_id,
            role="secondary",
            credential_store=MagicMock(),
            token_lifecycle=MagicMock(),
            session_factory=MagicMock,
            feed_source=None,
            store_name=name,
        )

    with pytest.raises(BrokerError) as excinfo:
        validate_account_registry((
            binding(PRIMARY_ID, None),
            binding(SECONDARY_ID, ".credentials.ftmo"),
            binding(SECONDARY_ID, ".credentials.dup"),
        ))
    msg = str(excinfo.value)
    assert str(SECONDARY_ID) in msg
    assert ".credentials.ftmo" in msg and ".credentials.dup" in msg


def test_validate_account_registry_clean_passes() -> None:
    def binding(account_id: int, name: str | None, role: str) -> AccountBinding:
        return AccountBinding(
            account_id=account_id,
            role=role,
            credential_store=MagicMock(),
            token_lifecycle=MagicMock(),
            session_factory=MagicMock,
            feed_source=None,
            store_name=name,
        )

    validate_account_registry((
        binding(PRIMARY_ID, None, "primary"),
        binding(SECONDARY_ID, ".credentials.ftmo", "secondary"),
    ))


def test_build_components_warns_shared_token_primary_extra(
    tmp_path, monkeypatch, caplog
) -> None:
    """rin r1 M1 regression — PRODUCTION shape (boot composition).

    The WARNING must fire from the SAME code path production uses:
    ``build_components`` warning over ``components.account_bindings``
    (primary + extras). A canonical JSON store (primary) and an extra KV
    store (secondary) carrying an IDENTICAL access token is the most
    likely operator mistake (design decision 2) — the pre-rework wiring
    warned over extras only and was dead code for exactly this case.
    Synthetic material only — no real credential values.
    """
    (tmp_path / "data").mkdir()
    write_json_store(
        tmp_path / "data" / ".credentials",
        {
            "version": 1,
            "client_id": "cid-synthetic",
            "client_secret": "sec-synthetic",
            "access_token": "primary-access-synthetic",  # SAME token as extra
            "refresh_token": "refresh-synthetic",
            "account_id": PRIMARY_ID,
            "trader_login": PRIMARY_ID,
        },
    )
    write_kv_store(
        tmp_path / "data" / ".credentials.ftmo",
        access_token="primary-access-synthetic",
    )
    monkeypatch.setenv(ACCOUNT_STORES_ENV, ".credentials.ftmo")
    config = make_config(tmp_path)
    with caplog.at_level(logging.WARNING, logger="ayumi.broker.service"):
        comps = build_components(config)
    # The warned-over set IS the production binding set: primary + extras.
    assert [b.account_id for b in comps.account_bindings] == [
        PRIMARY_ID, SECONDARY_ID,
    ]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert str(PRIMARY_ID) in msg and str(SECONDARY_ID) in msg
    assert "SHARED access token" in msg
    # Store NAMES surface; token material never does.
    assert "canonical store" in msg and ".credentials.ftmo" in msg
    assert "primary-access-synthetic" not in msg
    assert "ftmo-access-synthetic" not in msg


def test_warn_shared_tokens_silent_when_distinct(tmp_path, caplog) -> None:
    (tmp_path / "data").mkdir()
    path = write_kv_store(tmp_path / "data" / ".credentials.ftmo")
    binding = AccountBinding(
        account_id=SECONDARY_ID,
        role=ROLE_SECONDARY,
        credential_store=KeyValueCredentialStore(path),
        token_lifecycle=MagicMock(),
        session_factory=MagicMock,
        feed_source=None,
        store_name=".credentials.ftmo",
    )
    primary_binding = AccountBinding(
        account_id=PRIMARY_ID,
        role="primary",
        credential_store=make_primary_store(),
        token_lifecycle=MagicMock(),
        session_factory=MagicMock,
        feed_source=None,
        store_name=None,
    )
    with caplog.at_level(logging.WARNING, logger="ayumi.broker.service"):
        warn_shared_tokens((primary_binding, binding))
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


# ══ M2/M3: dual-owner loop, aggregate IPC, account routing, halt roles ════
#
# Full-process tests: run_broker on a thread with ONE hub, TWO owners
# (primary ACCT_SLOT_A + secondary ACCT_SLOT_C), real unix-socket IPC, fake
# sessions. No network, no adapter connections.

import threading
import time as _time
from datetime import datetime as _dt_datetime, timedelta as _timedelta, timezone as _tz

from adapters.ctrader.protocols import SessionState
from ctrader_broker.client import BrokerClient, BrokerFeedClient
from ctrader_broker.config import BrokerConfig
from ctrader_broker.errors import BrokerProtocolError
from ctrader_broker.protocol import E_BAD_REQUEST
from ctrader_broker.service import Components, run_broker


class LoopFakeSession:
    """Programmable fake session for full-loop tests."""

    def __init__(self, *, connect_raises: Exception | None = None) -> None:
        self._state = SessionState.DISCONNECTED
        self.connect_calls = 0
        self.connect_raises = connect_raises
        self.disconnects = 0

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def is_operational(self) -> bool:
        return self._state in (SessionState.CONNECTED, SessionState.SUBSCRIBED)

    def connect(self) -> bool:
        self.connect_calls += 1
        if self.connect_raises is not None:
            raise self.connect_raises
        self._state = SessionState.CONNECTED
        return True

    def disconnect(self) -> None:
        self.disconnects += 1
        self._state = SessionState.DISCONNECTED


class LoopFeedSource:
    """Duck-typed feed source with test-fired emit hooks (per account)."""

    def __init__(self) -> None:
        self._tick_cbs: list = []
        self._bar_cbs: list = []

    def on_tick(self, cb) -> None:
        self._tick_cbs.append(cb)

    def on_bar_closed(self, cb) -> None:
        self._bar_cbs.append(cb)

    def attach(self, session, account_id) -> bool:
        return True

    def subscribed_symbol_names(self) -> list[str]:
        return ["XAUUSD", "EURUSD"]

    def emit_bar(self, key, bar) -> None:
        for cb in self._bar_cbs:
            cb(key, bar)

    def emit_tick(self, tick) -> None:
        for cb in self._tick_cbs:
            cb(tick)


class EventCollector:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.lock = threading.Lock()

    def on_event(self, event: str, data: dict) -> None:
        with self.lock:
            self.events.append((event, data))

    def of(self, event: str) -> list[dict]:
        with self.lock:
            return [d for e, d in self.events if e == event]


def make_store_lifecycle(account_id: int, access_token: str):
    store = MagicMock()
    store.get.return_value = SimpleNamespace(
        client_id="c", client_secret="s", access_token=access_token,
        refresh_token="r", account_id=account_id, trader_login=account_id,
        expires_at=None,
    )
    lifecycle = MagicMock()
    lifecycle.expires_at = _dt_datetime.now(_tz.utc) + _timedelta(days=20)
    lifecycle.ensure_valid.return_value = access_token
    return store, lifecycle


def make_binding(account_id: int, session, *, role: str = "secondary", feed=None, store_name: str | None = None):
    store, lifecycle = make_store_lifecycle(account_id, f"tok-{account_id}")
    return AccountBinding(
        account_id=account_id,
        role=role,
        credential_store=store,
        token_lifecycle=lifecycle,
        session_factory=lambda: session,
        feed_source=feed,
        store_name=store_name if store_name is not None else f".fake-{account_id}",
    )


class DualProcess:
    """run_broker on a thread with a real IPC loop (dual-account)."""

    def __init__(self, tmp_path: Path, components: Components) -> None:
        self.socket = tmp_path / "dual.sock"
        self.config = BrokerConfig(
            root=tmp_path,
            socket_path=self.socket,
            watch_interval_s=0.05,
            token_check_interval_s=3600.0,
            reconnect_base_s=0.05,
            reconnect_cap_s=0.2,
            positions_push_interval_s=0.1,
        )
        self.components = components
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.exit_code: int | None = None

    def start(self) -> None:
        self.stop = threading.Event()

        def target() -> None:
            self.exit_code = run_broker(
                self.config, self.components, stop_event=self.stop
            )

        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()

    def wait_session_up(self, client: BrokerClient, timeout: float = 5.0) -> None:
        deadline = _time.monotonic() + timeout
        last_err: Exception | None = None
        while _time.monotonic() < deadline:
            try:
                if client.status().get("connected"):
                    return
            except Exception as exc:  # noqa: BLE001 — retry until deadline
                last_err = exc
            _time.sleep(0.05)
        raise AssertionError(f"primary session never came up (last={last_err})")

    def stop_broker(self, timeout: float = 10.0) -> int | None:
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=timeout)
        return self.exit_code


def make_dual_components(
    primary_session,
    secondary_session,
    *,
    primary_feed=None,
    secondary_feed=None,
    order_submit_fn=None,
    positions_fn=None,
):
    store, lifecycle = make_store_lifecycle(PRIMARY_ID, "primary-access-synthetic")
    return Components(
        credential_store=store,
        token_lifecycle=lifecycle,
        session_factory=lambda: primary_session,
        account_id_hint=PRIMARY_ID,
        positions_fn=positions_fn,
        order_submit_fn=order_submit_fn,
        feed_source=primary_feed,
        extra_accounts=(
            make_binding(SECONDARY_ID, secondary_session, feed=secondary_feed),
        ),
    )


def wait_until_dual(predicate, timeout: float = 5.0, msg: str = "condition not met") -> None:
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if predicate():
            return
        _time.sleep(0.02)
    raise AssertionError(msg)


# ── Aggregate status surface ───────────────────────────────────────────────


def test_dual_status_aggregate_and_legacy_fields(tmp_path) -> None:
    proc = DualProcess(tmp_path, make_dual_components(
        LoopFakeSession(), LoopFakeSession()))
    proc.start()
    try:
        client = BrokerClient(proc.socket)
        proc.wait_session_up(client)
        status = client.status()
        # Legacy top-level fields = PRIMARY account (unchanged shape).
        assert status["account_id"] == PRIMARY_ID
        assert status["connected"] is True
        # Additive aggregate surface (sorted numerically ascending).
        assert status["accounts_held"] == sorted([PRIMARY_ID, SECONDARY_ID])
        accounts = status["accounts"]
        assert set(accounts) == {str(PRIMARY_ID), str(SECONDARY_ID)}
        assert accounts[str(PRIMARY_ID)]["account_id"] == PRIMARY_ID
        assert accounts[str(PRIMARY_ID)]["role"] == "primary"
        assert accounts[str(SECONDARY_ID)]["role"] == "secondary"
        assert accounts[str(SECONDARY_ID)]["connected"] is True
        assert accounts[str(SECONDARY_ID)]["halted"] is False
        # ping ignores account_id (legacy shape).
        assert client.ping()["connected"] is True
    finally:
        assert proc.stop_broker() == 0


def test_single_owner_status_has_no_aggregate_keys(tmp_path) -> None:
    """Rollback contract: one account → legacy dispatcher, NO accounts key."""
    store, lifecycle = make_store_lifecycle(PRIMARY_ID, "primary-access-synthetic")
    comps = Components(
        credential_store=store,
        token_lifecycle=lifecycle,
        session_factory=lambda: LoopFakeSession(),
        account_id_hint=PRIMARY_ID,
    )
    proc = DualProcess(tmp_path, comps)
    proc.start()
    try:
        client = BrokerClient(proc.socket)
        proc.wait_session_up(client)
        status = client.status()
        assert status["account_id"] == PRIMARY_ID
        assert "accounts" not in status
        assert "accounts_held" not in status
    finally:
        assert proc.stop_broker() == 0


# ── Per-account routing ────────────────────────────────────────────────────


def test_positions_and_account_route_to_requested_owner(tmp_path) -> None:
    routed: list[tuple[Any, int]] = []

    def positions_fn(session, account_id, timeout=None):
        routed.append((session, account_id))
        return [SimpleNamespace(
            position_id=1, symbol="XAUUSD", side="buy", volume_lots=1,
            entry_price=1, sl=None, tp=None, unrealized_pnl=0, open_time=None,
        )]

    primary_session = LoopFakeSession()
    secondary_session = LoopFakeSession()
    proc = DualProcess(tmp_path, make_dual_components(
        primary_session, secondary_session, positions_fn=positions_fn))
    proc.start()
    try:
        client = BrokerClient(proc.socket)
        proc.wait_session_up(client)
        wait_until_dual(lambda: len(routed) == 0)  # no-op warmup
        client.positions(account_id=SECONDARY_ID)
        wait_until_dual(lambda: routed and routed[-1][1] == SECONDARY_ID)
        assert routed[-1][0] is secondary_session  # THE requested account's session
        client.positions()  # default → primary
        wait_until_dual(lambda: routed[-1][1] == PRIMARY_ID)
        assert routed[-1][0] is primary_session
        with pytest.raises(BrokerProtocolError) as excinfo:
            client.positions(account_id=999999)
        assert excinfo.value.error_code == E_BAD_REQUEST
        assert str(SECONDARY_ID) in str(excinfo.value)
    finally:
        assert proc.stop_broker() == 0


def test_send_order_routes_to_requested_account(tmp_path) -> None:
    routed: list[tuple[Any, int]] = []

    def order_submit_fn(session, account_id, params):
        routed.append((session, account_id))
        return {"order_id": f"ord-{account_id}-{len(routed)}", "status": "submitted",
                "action": "open", "symbol": params["symbol"], "accepted": True}

    primary_session = LoopFakeSession()
    secondary_session = LoopFakeSession()
    proc = DualProcess(tmp_path, make_dual_components(
        primary_session, secondary_session, order_submit_fn=order_submit_fn))
    proc.start()
    try:
        client = BrokerClient(proc.socket)
        proc.wait_session_up(client)
        client.request("send-order", {"action": "open", "symbol": "EURUSD",
                                      "side": "buy", "type": "market",
                                      "volume_lots": 0.01,
                                      "account_id": SECONDARY_ID})
        wait_until_dual(lambda: routed and routed[-1][1] == SECONDARY_ID)
        assert routed[-1][0] is secondary_session
        client.request("send-order", {"action": "open", "symbol": "EURUSD",
                                      "side": "buy", "type": "market",
                                      "volume_lots": 0.01})
        wait_until_dual(lambda: routed[-1][1] == PRIMARY_ID)
        assert routed[-1][0] is primary_session
    finally:
        assert proc.stop_broker() == 0


# ── Feed isolation + additive account_id on event frames ──────────────────


def test_feed_subscriptions_are_account_scoped(tmp_path) -> None:
    primary_feed = LoopFeedSource()
    secondary_feed = LoopFeedSource()
    proc = DualProcess(tmp_path, make_dual_components(
        LoopFakeSession(), LoopFakeSession(),
        primary_feed=primary_feed, secondary_feed=secondary_feed))
    proc.start()
    try:
        client = BrokerClient(proc.socket)
        proc.wait_session_up(client)
        c1, col1 = None, EventCollector()
        c2, col2 = None, EventCollector()
        c1 = BrokerFeedClient(proc.socket, timeout_s=2.0, reconnect_delay_s=0.1,
                              on_event=col1.on_event)
        c2 = BrokerFeedClient(proc.socket, timeout_s=2.0, reconnect_delay_s=0.1,
                              on_event=col2.on_event)
        r1 = c1.subscribe(["bar"], ["XAUUSD"])  # default → PRIMARY stream
        r2 = c2.subscribe(["bar"], ["XAUUSD"], account_id=SECONDARY_ID)
        assert r1.get("account_id") == PRIMARY_ID
        assert r2.get("account_id") == SECONDARY_ID
        # Fire from BOTH owners.
        primary_feed.emit_bar("XAUUSD:M1", {"symbol": "XAUUSD", "close": 1.0})
        secondary_feed.emit_bar("XAUUSD:M1", {"symbol": "XAUUSD", "close": 2.0})
        wait_until_dual(lambda: col2.of("bar"), msg="secondary client never got its bar")
        wait_until_dual(lambda: col1.of("bar"), msg="primary client never got its bar")
        # Isolation: each client received ONLY its own account's event.
        assert len(col1.of("bar")) == 1
        assert col1.of("bar")[0]["account_id"] == PRIMARY_ID
        assert col1.of("bar")[0]["close"] == 1.0
        assert len(col2.of("bar")) == 1
        assert col2.of("bar")[0]["account_id"] == SECONDARY_ID
        assert col2.of("bar")[0]["close"] == 2.0
        c1.close()
        c2.close()
    finally:
        assert proc.stop_broker() == 0


# ── Halt semantics (M3) ────────────────────────────────────────────────────


def test_secondary_permanent_halt_is_loud_nonfatal(tmp_path) -> None:
    from adapters.ctrader.session import SessionAuthError

    secondary = LoopFakeSession(connect_raises=SessionAuthError("auth rejected"))
    primary = LoopFakeSession()
    proc = DualProcess(tmp_path, make_dual_components(primary, secondary))
    proc.start()
    try:
        client = BrokerClient(proc.socket)
        proc.wait_session_up(client)
        wait_until_dual(lambda: secondary.connect_calls >= 1)
        status = client.status()
        acct = status["accounts"][str(SECONDARY_ID)]
        assert acct["halted"] is True
        assert acct["halted_reason"]
        assert acct["connected"] is False
        # Process still serves: primary stays healthy.
        assert status["connected"] is True
        health = client.health()
        assert health["healthy"] is True  # legacy field = PRIMARY truth
        assert health["accounts"][str(SECONDARY_ID)]["healthy"] is False
        assert health["all_accounts_healthy"] is False
        # Secondary stopped reconnecting after permanent halt (no retry loop).
        attempts_after_halt = secondary.connect_calls
        _time.sleep(0.4)
        assert secondary.connect_calls == attempts_after_halt
    finally:
        assert proc.stop_broker() == 0


def test_primary_permanent_halt_still_exits_2(tmp_path) -> None:
    from adapters.ctrader.session import SessionAuthError

    primary = LoopFakeSession(connect_raises=SessionAuthError("auth rejected"))
    proc = DualProcess(tmp_path, make_dual_components(
        primary, LoopFakeSession()))
    proc.start()
    proc.thread.join(timeout=10)
    assert proc.exit_code == 2
    assert primary.connect_calls <= 2  # no silent retry loop


def test_duplicate_registry_refuses_boot_exit2(tmp_path, monkeypatch) -> None:
    """Two stores claiming ONE account → loud exit-2, no socket takeover."""
    primary_session = LoopFakeSession()
    store, lifecycle = make_store_lifecycle(PRIMARY_ID, "primary-access-synthetic")
    comps = Components(
        credential_store=store,
        token_lifecycle=lifecycle,
        session_factory=lambda: primary_session,
        account_id_hint=PRIMARY_ID,
        extra_accounts=(
            make_binding(SECONDARY_ID, LoopFakeSession(), store_name=".credentials.a"),
            make_binding(SECONDARY_ID, LoopFakeSession(), store_name=".credentials.b"),
        ),
    )
    config = BrokerConfig(root=tmp_path, socket_path=tmp_path / "dup.sock",
                          watch_interval_s=0.05, token_check_interval_s=3600.0)
    holder: dict[str, int] = {}
    thread = threading.Thread(
        target=lambda: holder.update(code=run_broker(config, comps, stop_event=threading.Event())),
        daemon=True,
    )
    thread.start()
    thread.join(timeout=10)
    assert holder.get("code") == 2
    assert not (tmp_path / "dup.sock").exists()
    assert primary_session.connect_calls == 0  # refused BEFORE any session


def test_teardown_disconnects_both_sessions(tmp_path) -> None:
    primary = LoopFakeSession()
    secondary = LoopFakeSession()
    proc = DualProcess(tmp_path, make_dual_components(primary, secondary))
    proc.start()
    client = BrokerClient(proc.socket)
    proc.wait_session_up(client)
    assert proc.stop_broker() == 0
    assert primary.disconnects == 1
    assert secondary.disconnects == 1
    assert not proc.socket.exists()  # socket removed (clean teardown)
