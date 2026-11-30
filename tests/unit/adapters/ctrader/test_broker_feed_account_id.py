"""Card 3ebc5f12 — BrokerSpotFeed per-account routing (adapter side).

Fake-IPC only (no sockets, no broker service, no live unit). Covers:

  * configured account_id rides subscribe-feed params AND every order
    route (new_order params.account_id; positions sweep params);
  * fail-closed binding guard: an id NOT in status.accounts_held → loud
    start() False, subscribe never attempted, no primary fallback;
  * fail-closed binding guard: held id with connected=false → start()
    False;
  * default wire shape unchanged: no account_id → subscribe/orders/
    positions carry NO account_id (legacy primary behavior);
  * client.account_binding_ok truth table (held+connected ok; unheld,
    disconnected, malformed status all fail closed).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed
from ctrader_broker.client import account_binding_ok
from ctrader_broker.errors import BrokerProtocolError
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOATradeSide

ACCT_PRIMARY = 11111111   # fake test id (real ids never in tracked files)
ACCT_SECOND = 22222222    # fake test id

EURUSD_SID = 10_000 + 1   # adapter-local id space (10_000 + idx)


def _status_payload(*, held, connected):
    return {
        "accounts_held": list(held),
        "accounts": {
            str(h): {"connected": bool(connected(h))} for h in held
        },
    }


class FakeAcctClient:
    """Fake BrokerFeedClient recording account_id on every wire call."""

    def __init__(self, *, status=None):
        self.status = status or {}
        self.subscribe_calls: list[dict] = []
        self.sent_orders: list[dict] = []
        self.request_calls: list[tuple[str, dict]] = []
        self.client_id = 7

    # factory-shaped: accept + swallow the feed's ctor kwargs
    def __call__(self, **kwargs):
        return self

    def subscribe(self, channels, symbols=None, *, account_id=None):
        self.subscribe_calls.append({
            "channels": list(channels),
            "symbols": list(symbols or []),
            "account_id": account_id,
        })
        return {"client_id": self.client_id}

    def send_order(self, params, *, timeout_s=None):
        self.sent_orders.append(dict(params))
        return {"order_id": f"ord-{len(self.sent_orders)}",
                "status": "submitted", "accepted": True}

    def request(self, method, params=None, *, timeout_s=None):
        params = dict(params or {})
        self.request_calls.append((method, params))
        if method == "status":
            return self.status
        if method == "positions":
            return {"count": 0, "positions": []}
        return {}

    def close(self):
        pass


def _make_feed(client, *, account_id=None):
    feed = BrokerSpotFeed(
        ["EURUSD"], lot_size=100_000,
        account_id=account_id,
        client_factory=lambda **kw: client,
    )
    return feed


# ── account threading ─────────────────────────────────────────────────────


def test_subscribe_and_orders_carry_configured_account_id():
    client = FakeAcctClient(status=_status_payload(
        held=[ACCT_PRIMARY, ACCT_SECOND],
        connected=lambda h: True))
    feed = _make_feed(client, account_id=ACCT_SECOND)
    assert feed.start() is True
    assert client.subscribe_calls, "subscribe never attempted"
    assert client.subscribe_calls[0]["account_id"] == ACCT_SECOND

    order = feed.new_order(EURUSD_SID, ProtoOATradeSide.BUY, 1000, sl=1.0, tp=2.0)
    deadline = __import__("time").monotonic() + 5.0
    while not client.sent_orders and __import__("time").monotonic() < deadline:
        __import__("time").sleep(0.005)
    assert client.sent_orders, "order never hit the wire"
    assert client.sent_orders[0]["account_id"] == ACCT_SECOND

    # positions sweep rides the same id (inject a stale tracked position
    # so the sweep has a candidate to query against)
    feed._tracked_positions[4242] = {
        "order_id": "ord-1", "symbol": "EURUSD", "entry_price": 1.1,
        "direction": "LONG", "opened_monotonic": 0.0,
    }
    client.request_calls.clear()
    feed._reconcile_once()
    pos_calls = [p for m, p in client.request_calls if m == "positions"]
    assert pos_calls and pos_calls[0].get("account_id") == ACCT_SECOND
    feed.stop()


def test_default_wire_shape_unchanged_without_account():
    client = FakeAcctClient(status=_status_payload(
        held=[ACCT_PRIMARY], connected=lambda h: True))
    feed = _make_feed(client, account_id=None)
    assert feed.start() is True
    # legacy shape: NO account_id key anywhere on the wire
    assert all(c["account_id"] is None for c in client.subscribe_calls)
    order = feed.new_order(EURUSD_SID, ProtoOATradeSide.BUY, 1000, sl=1.0, tp=2.0)
    deadline = __import__("time").monotonic() + 5.0
    while not client.sent_orders and __import__("time").monotonic() < deadline:
        __import__("time").sleep(0.005)
    assert client.sent_orders
    assert "account_id" not in client.sent_orders[0]
    feed._tracked_positions[4242] = {
        "order_id": "ord-1", "symbol": "EURUSD", "entry_price": 1.1,
        "direction": "LONG", "opened_monotonic": 0.0,
    }
    client.request_calls.clear()
    feed._reconcile_once()
    pos_calls = [p for m, p in client.request_calls if m == "positions"]
    assert pos_calls and "account_id" not in pos_calls[0]
    feed.stop()


# ── fail-closed binding guard ─────────────────────────────────────────────


def test_guard_trips_on_unheld_account_id(capsys):
    client = FakeAcctClient(status=_status_payload(
        held=[ACCT_PRIMARY], connected=lambda h: True))
    feed = _make_feed(client, account_id=ACCT_SECOND)
    assert feed.start() is False
    # subscribe must NEVER have been attempted on the wrong account
    assert client.subscribe_calls == []
    feed.stop()


def test_guard_trips_on_disconnected_account_id():
    client = FakeAcctClient(status=_status_payload(
        held=[ACCT_PRIMARY, ACCT_SECOND],
        connected=lambda h: h == ACCT_PRIMARY))  # second held but down
    feed = _make_feed(client, account_id=ACCT_SECOND)
    assert feed.start() is False
    assert client.subscribe_calls == []
    feed.stop()


def test_guard_trips_when_status_unreadable():
    from ctrader_broker.errors import BrokerUnavailableError

    client = FakeAcctClient()
    client.status = None  # sentinel → request raises

    def request(method, params=None, *, timeout_s=None):
        if method == "status":
            raise BrokerUnavailableError("status unreachable")
        return FakeAcctClient.request(client, method, params,
                                      timeout_s=timeout_s)

    client.request = request
    feed = _make_feed(client, account_id=ACCT_SECOND)
    assert feed.start() is False
    assert client.subscribe_calls == []
    feed.stop()


# ── account_binding_ok truth table ────────────────────────────────────────


def test_account_binding_ok_truth_table():
    held_both = [ACCT_PRIMARY, ACCT_SECOND]
    ok_status = _status_payload(held=held_both, connected=lambda h: True)
    ok, why = account_binding_ok(ok_status, ACCT_SECOND)
    assert ok is True and why == "account_held_and_connected"

    unheld = _status_payload(held=[ACCT_PRIMARY], connected=lambda h: True)
    ok, why = account_binding_ok(unheld, ACCT_SECOND)
    assert ok is False and why == "account_not_held"

    disc = _status_payload(
        held=held_both, connected=lambda h: h == ACCT_PRIMARY)
    ok, why = account_binding_ok(disc, ACCT_SECOND)
    assert ok is False and why == "account_not_connected"

    for bad in ({}, {"accounts_held": "junk", "accounts": {}},
                {"accounts_held": held_both},
                {"accounts_held": held_both, "accounts": {}}):
        ok, _ = account_binding_ok(bad, ACCT_SECOND)
        assert ok is False, bad
