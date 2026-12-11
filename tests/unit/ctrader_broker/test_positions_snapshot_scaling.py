"""Card f6f22701 — positions snapshot scaling through the IPC session seam.

Proves the session-owner positions seam serves per-symbol-scaled,
real-named positions for EVERY held account:

* the production wiring in ``ctrader_broker/service.build_components``
  injects ``adapters.ctrader.account_state.get_open_positions`` as
  ``positions_fn`` — the reconcile path that resolves the per-symbol
  catalog (lotSize + symbolName) on THE owned session (card d6f9384d +
  the f6f22701 loud-fallback seam);
* ``BrokerSessionOwner.positions_snapshot`` serializes that path's
  ``Position`` rows (Decimal-safe) — 0.77 lots / EURUSD stays 0.77 /
  EURUSD through the IPC wire shape;
* per-account isolation: primary and SECONDARY owners each call their
  seam with THEIR OWN session + account id (card adeb77e3 posture).

All fakes — no network, no Twisted reactor, no live broker IPC.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from adapters.ctrader.account_state import get_open_positions
from adapters.ctrader.protocols import SessionState
from ctrader_broker.config import BrokerConfig
from ctrader_broker.session_owner import BrokerSessionOwner

from tests.fixtures.synthetic_ids import (
    SYNTHETIC_ACCOUNT_A,
    SYNTHETIC_ACCOUNT_B,
)

ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)
ACCT_SLOT_B = int(SYNTHETIC_ACCOUNT_B)


class FakeSession:
    def __init__(self) -> None:
        self._state = SessionState.DISCONNECTED

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def is_operational(self) -> bool:
        return self._state in (SessionState.CONNECTED, SessionState.SUBSCRIBED)

    def connect(self) -> bool:
        self._state = SessionState.CONNECTED
        return True

    def disconnect(self) -> None:
        self._state = SessionState.DISCONNECTED


def make_owner(
    tmp_path: Path,
    session: FakeSession,
    account_id: int,
    positions_fn=None,
) -> BrokerSessionOwner:
    config = BrokerConfig(
        root=tmp_path,
        token_check_interval_s=3600.0,
        watch_interval_s=0.05,
        reconnect_base_s=0.05,
        reconnect_cap_s=0.2,
    )
    store = MagicMockStore(account_id)
    lifecycle = SimpleNamespace(
        expires_at=datetime.now(timezone.utc) + timedelta(days=20),
        ensure_valid=lambda: "t",
    )
    return BrokerSessionOwner(
        config,
        session_factory=lambda: session,
        credential_store=store,
        token_lifecycle=lifecycle,
        positions_fn=positions_fn,
        account_id=account_id,
    )


class MagicMockStore(SimpleNamespace):
    """Duck store: .get() → credentials namespace."""

    def __init__(self, account_id: int) -> None:
        super().__init__(
            get=lambda: SimpleNamespace(
                client_id="c",
                client_secret="s",
                access_token="t",
                refresh_token="r",
                account_id=account_id,
                trader_login=account_id,
                expires_at=None,
            )
        )


def _position(position_id: str, symbol: str, lots: str) -> SimpleNamespace:
    return SimpleNamespace(
        position_id=position_id,
        symbol=symbol,
        side="BUY",
        volume_lots=Decimal(lots),
        entry_price=Decimal("1.08883"),
        sl=None,
        tp=Decimal("1.09"),
        open_time=None,
        unrealized_pnl=Decimal("0"),
    )


def drive(owner: BrokerSessionOwner, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        owner.fire_due()
        if owner.stop_requested:
            return
        time.sleep(0.01)


class TestProductionWiring:
    def test_build_components_wires_get_open_positions(self, tmp_path, monkeypatch):
        """Production composition must inject the catalog-resolving
        reconcile adapter (per-symbol lotSize + real names) as the
        positions seam — the f6f22701 read-path root cause was wiring a
        scaling-unaware callable here. Functional assertion: build the
        production components and inspect the LIVE positions_fn binding
        (card a1407a58 r3 — replaces the inspect.getsource substring
        tripwire, which broke when the r1 partial-bind reformatted the
        source; Rin f6f22701 LOW-1 predicted exactly this coupling)."""
        import functools
        import json

        import ctrader_broker.service as service

        (tmp_path / "data").mkdir()
        creds = {
            "version": 1,
            "client_id": "cid-synthetic",
            "client_secret": "sec-synthetic",
            "access_token": "access-synthetic",
            "refresh_token": "refresh-synthetic",
            "account_id": ACCT_SLOT_A,
            "trader_login": ACCT_SLOT_A,
        }
        cred_path = tmp_path / "data" / ".credentials"
        cred_path.write_text(json.dumps(creds))
        config = BrokerConfig(
            root=tmp_path,
            watch_interval_s=3600.0,
            token_check_interval_s=3600.0,
        )

        # Without the a1407a58 env hook: the seam must CALL THE adapter,
        # not merely retain a reference to it.
        monkeypatch.delenv("AYUMI_SYMBOL_ID_MAP", raising=False)
        calls = []

        def spy_get_open_positions(session, account_id, **kwargs):
            calls.append((session, account_id, kwargs))
            return []

        monkeypatch.setattr(service, "get_open_positions", spy_get_open_positions)
        comps = service.build_components(config)
        assert callable(comps.positions_fn)
        import threading
        api = SimpleNamespace(
            _lock=threading.RLock(),
            _symbol_lots={12345: 1},
            _symbol_ids={"EURUSD": 12345},
        )
        session = SimpleNamespace(_get_order_api=lambda: api)
        comps.positions_fn(session, ACCT_SLOT_A, timeout=1)
        assert calls[-1][0] is session
        assert calls[-1][1] == ACCT_SLOT_A
        assert calls[-1][2]["lot_size_lookup"]
        assert calls[-1][2]["symbol_catalog"] == {12345: ("EURUSD", 1)}
        assert "symbol_id_map" not in calls[-1][2]

        # With the hook, the real adapter call must carry the parsed
        # symbol_id_map plumbing (r1 design — applied only after catalog
        # + bounded retry miss, loud-logged in the adapter).
        monkeypatch.setenv("AYUMI_SYMBOL_ID_MAP", "12345:EURUSD:1")
        comps = service.build_components(config)
        assert callable(comps.positions_fn)
        comps.positions_fn(session, ACCT_SLOT_A, timeout=1)
        assert calls[-1][2]["symbol_id_map"] == {12345: ("EURUSD", 1)}


class TestSnapshotScaling:
    def test_snapshot_serves_scaled_volume_and_real_symbol(self, tmp_path):
        """A catalog-resolved 0.77-lot EURUSD Position survives the IPC
        serialization unchanged — no 100x inflation, no placeholder."""
        seen: dict = {}

        def positions_fn(session, account_id, timeout=8.0):
            seen["session"] = session
            seen["account_id"] = account_id
            return [_position("111", "EURUSD", "0.77")]

        owner = make_owner(
            tmp_path, FakeSession(), ACCT_SLOT_A, positions_fn=positions_fn
        )
        owner.start()
        drive(owner, 0.5)
        payload = owner.positions_snapshot()
        assert payload["count"] == 1
        pos = payload["positions"][0]
        assert pos["symbol"] == "EURUSD"
        assert pos["volume_lots"] == "0.77"  # Decimal → str, JSON-safe
        # The seam called THE owned session with ITS account id:
        assert seen["session"] is owner._session
        assert seen["account_id"] == ACCT_SLOT_A


class TestPerAccountIsolation:
    def test_two_owners_two_accounts_independent_seams(self, tmp_path):
        """Primary and SECONDARY owners resolve through separate seams on
        their own sessions — an account-A catalog can never answer for
        account B (card adeb77e3 dual-account posture)."""
        calls: list[tuple[int, str]] = []

        def make_fn(tag: str, lots: str, symbol: str):
            def positions_fn(session, account_id, timeout=8.0):
                calls.append((account_id, tag))
                return [_position(f"{tag}-{account_id}", symbol, lots)]

            return positions_fn

        session_a = FakeSession()
        session_b = FakeSession()
        owner_a = make_owner(
            tmp_path / "a", session_a, ACCT_SLOT_A,
            positions_fn=make_fn("A", "0.77", "EURUSD"),
        )
        owner_b = make_owner(
            tmp_path / "b", session_b, ACCT_SLOT_B,
            positions_fn=make_fn("B", "0.5", "USDJPY"),
        )
        owner_a.start()
        owner_b.start()
        drive(owner_a, 0.5)
        drive(owner_b, 0.5)

        snap_a = owner_a.positions_snapshot()
        snap_b = owner_b.positions_snapshot()
        assert snap_a["positions"][0]["symbol"] == "EURUSD"
        assert snap_a["positions"][0]["volume_lots"] == "0.77"
        assert snap_b["positions"][0]["symbol"] == "USDJPY"
        assert snap_b["positions"][0]["volume_lots"] == "0.5"
        # Each owner's seam fired with its OWN session + account id:
        assert {acct for acct, _ in calls} == {ACCT_SLOT_A, ACCT_SLOT_B}
        assert owner_a._session is session_a
        assert owner_b._session is session_b
