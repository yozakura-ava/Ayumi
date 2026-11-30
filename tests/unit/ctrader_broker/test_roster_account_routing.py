"""Card 3ebc5f12 — roster per-account routing (engine resolution + two-client
two-account regression).

Fake-IPC only. Covers:

  * two clients / two accounts: each BrokerSpotFeed binds its OWN client,
    and subscribe + order params carry each roster's configured id —
    never a cross-account mix-up (the research-account cross-trade
    regression);
  * engine account resolution: ForwardTestConfig.account numeric id,
    AYUMI_ROSTER_ACCOUNT env fallback (config wins), slot alias
    resolution fail-closed (unresolvable alias → loud start refusal, no
    primary fallback), junk id → loud refusal;
  * client.account_binding_ok guard trips: unheld id, held-but-
    disconnected id, malformed status — every shape fails closed.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed
from adapters.ctrader.forward_test_engine import ForwardTestEngine
from ctrader_broker.client import account_binding_ok
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOATradeSide

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_A = int(SYNTHETIC_ACCOUNT_A)   # fake test id
ACCT_B = int(SYNTHETIC_ACCOUNT_B)   # fake test id

EURUSD_SID = 10_000 + 1


class FakeAcctClient:
    def __init__(self, *, status):
        self.status = status
        self.subscribe_calls: list[dict] = []
        self.sent_orders: list[dict] = []
        self.client_id = 7

    def subscribe(self, channels, symbols=None, *, account_id=None):
        self.subscribe_calls.append({
            "channels": list(channels), "symbols": list(symbols or []),
            "account_id": account_id,
        })
        return {"client_id": self.client_id}

    def send_order(self, params, *, timeout_s=None):
        self.sent_orders.append(dict(params))
        return {"order_id": f"ord-{len(self.sent_orders)}",
                "status": "submitted", "accepted": True}

    def request(self, method, params=None, *, timeout_s=None):
        if method == "status":
            return self.status
        if method == "positions":
            return {"count": 0, "positions": []}
        return {}

    def close(self):
        pass


def _status(held, connected_ids):
    return {
        "accounts_held": list(held),
        "accounts": {str(h): {"connected": h in connected_ids} for h in held},
    }


def _feed(client, account_id):
    # Card 62a741f3: the guard probes status via a one-shot status client
    # (NOT the pre-connect feed client); the fake doubles as both here.
    return BrokerSpotFeed(
        ["EURUSD"], lot_size=100_000, account_id=account_id,
        client_factory=lambda **kw: client,
        status_client_factory=lambda: client,
    )


def _wire_order(feed, client):
    import time
    feed.new_order(EURUSD_SID, ProtoOATradeSide.BUY, 1000, sl=1.0, tp=2.0)
    deadline = time.monotonic() + 5.0
    while not client.sent_orders and time.monotonic() < deadline:
        time.sleep(0.005)


# ── two clients / two accounts ────────────────────────────────────────────


def test_two_clients_two_accounts_route_their_own_ids():
    status = _status([ACCT_A, ACCT_B], {ACCT_A, ACCT_B})
    client_a = FakeAcctClient(status=status)
    client_b = FakeAcctClient(status=status)
    feed_a = _feed(client_a, ACCT_A)
    feed_b = _feed(client_b, ACCT_B)
    assert feed_a.start() is True
    assert feed_b.start() is True

    # each stream subscribed on ITS OWN account
    assert client_a.subscribe_calls[0]["account_id"] == ACCT_A
    assert client_b.subscribe_calls[0]["account_id"] == ACCT_B

    # orders routed per roster, no cross-talk
    _wire_order(feed_a, client_a)
    _wire_order(feed_b, client_b)
    assert [o["account_id"] for o in client_a.sent_orders] == [ACCT_A]
    assert [o["account_id"] for o in client_b.sent_orders] == [ACCT_B]
    feed_a.stop()
    feed_b.stop()


def test_second_roster_guard_trips_when_its_account_not_held():
    # broker holds ONLY the primary (the Nov 30 boot shape): the second
    # roster must refuse, not silently trade the primary.
    status = _status([ACCT_A], {ACCT_A})
    client_b = FakeAcctClient(status=status)
    feed_b = _feed(client_b, ACCT_B)
    assert feed_b.start() is False
    assert client_b.subscribe_calls == []
    feed_b.stop()


def test_second_roster_guard_trips_when_its_account_disconnected():
    status = _status([ACCT_A, ACCT_B], {ACCT_A})
    client_b = FakeAcctClient(status=status)
    feed_b = _feed(client_b, ACCT_B)
    assert feed_b.start() is False
    assert client_b.subscribe_calls == []
    feed_b.stop()


# ── engine-side resolution ────────────────────────────────────────────────


def _engine_with_config(**cfg):
    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    defaults = dict(
        account=None, broker_socket=None, symbols=["EURUSD"], symbol=None,
        symbol_lot_sizes=None,
    )
    defaults.update(cfg)
    engine._config = SimpleNamespace(**defaults)
    engine._market_feed = None  # _start_broker_feed may inspect/stop it
    return engine


def test_config_account_numeric_resolution():
    engine = _engine_with_config(account=str(ACCT_B))
    assert engine._resolve_broker_account_id() == ACCT_B


def test_env_fallback_and_config_wins(monkeypatch):
    monkeypatch.setenv("AYUMI_ROSTER_ACCOUNT", str(ACCT_A))
    engine = _engine_with_config(account=None)
    assert engine._resolve_broker_account_id() == ACCT_A
    engine = _engine_with_config(account=str(ACCT_B))
    assert engine._resolve_broker_account_id() == ACCT_B
    monkeypatch.delenv("AYUMI_ROSTER_ACCOUNT")
    assert _engine_with_config(account=None)._resolve_broker_account_id() is None


def test_junk_account_fails_closed_before_any_connection():
    engine = _engine_with_config(account="not-an-id")
    # loud refusal, start False — never a primary fallback
    assert engine._start_broker_feed() is False


def test_unresolvable_slot_alias_fails_closed(monkeypatch):
    monkeypatch.delenv("AYUMI_ROSTER_ACCOUNT", raising=False)
    engine = _engine_with_config(account="ACCT_SLOT_ZZ")
    with pytest.raises(ValueError):
        engine._resolve_broker_account_id()
    assert engine._start_broker_feed() is False


# ── guard truth table (client helper) ─────────────────────────────────────


def test_binding_guard_trips_all_fail_shapes():
    ok, why = account_binding_ok(_status([ACCT_A, ACCT_B], {ACCT_A, ACCT_B}), ACCT_B)
    assert (ok, why) == (True, "account_held_and_connected")
    ok, why = account_binding_ok(_status([ACCT_A], {ACCT_A}), ACCT_B)
    assert ok is False and why == "account_not_held"
    ok, why = account_binding_ok(_status([ACCT_A, ACCT_B], {ACCT_A}), ACCT_B)
    assert ok is False and why == "account_not_connected"
    ok, _ = account_binding_ok({}, ACCT_B)
    assert ok is False
    ok, _ = account_binding_ok({"accounts_held": "x", "accounts": {}}, ACCT_B)
    assert ok is False
