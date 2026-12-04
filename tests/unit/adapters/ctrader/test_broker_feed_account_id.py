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

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_PRIMARY = int(SYNTHETIC_ACCOUNT_A)   # fake test id (real ids never in tracked files)
ACCT_SECOND = int(SYNTHETIC_ACCOUNT_B)    # fake test id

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
    # Card 62a741f3: the guard probes status via a one-shot status client
    # (NOT the pre-connect feed client); the fake doubles as both here.
    feed = BrokerSpotFeed(
        ["EURUSD"], lot_size=100_000,
        account_id=account_id,
        client_factory=lambda **kw: client,
        status_client_factory=lambda: client,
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


# ── card 62a741f3: real-socket pre-connect guard regression ───────────────
# The mock-client tests above are exactly what missed the live bug: a
# BrokerFeedClient does NOT connect its socket until subscribe(), so the
# old guard (client.request('status') on the fresh feed client) always
# failed loud with 'broker feed client not connected'. These tests run
# the guard against a REAL unix socket server.


import socket as _socket  # noqa: E402
import threading as _threading  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

from ctrader_broker import BrokerFeedClient as _RealBrokerFeedClient
from ctrader_broker import protocol as _protocol


class _StatusThreadServer:
    """Real AF_UNIX threadserver answering protocol request frames.

    Serves ``status`` with the configured payload and records every
    ``subscribe-feed`` request (params include account_id when present).
    """

    def __init__(self, path, *, status_payload):
        self.path = _Path(path)
        self.status_payload = status_payload
        self.subscribe_requests: list[dict] = []
        self._stop = _threading.Event()
        self._srv = None
        self._conns: list = []

    def start(self):
        if self.path.exists():
            self.path.unlink()
        self._srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        self._srv.bind(str(self.path))
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        t = _threading.Thread(target=self._serve, daemon=True)
        t.start()
        return self

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except OSError:
                continue
            self._conns.append(conn)
            _threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        conn.settimeout(5.0)
        buf = b""
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(65536)
                except _socket.timeout:
                    continue
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    method, _params, req_id = _protocol.parse_request(line)
                    if method == "status":
                        reply = _protocol.encode_response_ok(
                            dict(self.status_payload), req_id=req_id)
                    elif method == "subscribe-feed":
                        self.subscribe_requests.append(dict(_params or {}))
                        reply = _protocol.encode_response_ok(
                            {"client_id": 7, **dict(_params or {})}, req_id=req_id)
                    else:
                        reply = _protocol.encode_response_ok({}, req_id=req_id)
                    conn.sendall(reply)
        except OSError:
            return
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def stop(self):
        self._stop.set()
        for c in self._conns:
            try:
                c.close()
            except OSError:
                pass
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
        try:
            self.path.unlink()
        except OSError:
            pass


def _ok_status(acct):
    return _status_payload(held=[acct], connected=lambda h: True)


def _make_real_feed(tmp_path, *, account_id, status_payload):
    """Fresh pre-connect REAL BrokerFeedClient + real one-shot guard probe.

    Neither the feed client nor the guard probe has touched the socket
    before start() — this is the exact live failure shape (run 7).
    """
    server = _StatusThreadServer(tmp_path / "broker.sock",
                                 status_payload=status_payload).start()
    feed = BrokerSpotFeed(
        ["EURUSD"], lot_size=100_000,
        socket_path=str(server.path),
        account_id=account_id,
        client_factory=lambda **kw: _RealBrokerFeedClient(**kw),
        # status_client_factory left at the PRODUCTION default: real
        # one-shot ctrader_broker.client.BrokerClient on socket_path.
    )
    return feed, server


def test_real_socket_guard_ok_with_fresh_pre_connect_client(tmp_path):
    feed, server = _make_real_feed(
        tmp_path, account_id=ACCT_SECOND, status_payload=_ok_status(ACCT_SECOND))
    try:
        assert feed.start() is True
        # the feed client only connected during subscribe, AFTER the guard
        assert feed._client._sock is not None
        assert server.subscribe_requests, "subscribe never attempted"
        assert server.subscribe_requests[0].get("account_id") == ACCT_SECOND
    finally:
        feed.stop()
        server.stop()


def test_real_socket_guard_refused_unheld_account(tmp_path):
    feed, server = _make_real_feed(
        tmp_path, account_id=ACCT_SECOND, status_payload=_ok_status(ACCT_PRIMARY))
    try:
        assert feed.start() is False
        # loud fail-closed: subscribe NEVER attempted, feed client socket
        # never even opened
        assert server.subscribe_requests == []
        assert feed._client is None
    finally:
        server.stop()


def test_real_socket_guard_refused_held_but_disconnected(tmp_path):
    held = [ACCT_PRIMARY, ACCT_SECOND]
    status = _status_payload(held=held, connected=lambda h: h == ACCT_PRIMARY)
    feed, server = _make_real_feed(tmp_path, account_id=ACCT_SECOND,
                                   status_payload=status)
    try:
        assert feed.start() is False
        assert server.subscribe_requests == []
    finally:
        server.stop()


def test_real_socket_guard_refused_when_socket_absent(tmp_path):
    feed = BrokerSpotFeed(
        ["EURUSD"], lot_size=100_000,
        socket_path=str(tmp_path / "missing.sock"),
        account_id=ACCT_SECOND,
        client_factory=lambda **kw: _RealBrokerFeedClient(**kw),
    )
    # one-shot BrokerClient hits an absent socket -> BrokerUnavailableError
    # -> guard fail-closed, start() False
    assert feed.start() is False
    assert feed._client is None


def test_primary_shape_yaml_numeric_account_engine_to_feed_start(tmp_path):
    """Runner yaml seam -> engine -> BrokerSpotFeed.start(), REAL socket.

    The PRIMARY roster shape: a numeric account loaded from the roster
    yaml reaches ForwardTestConfig.account and the engine's binding guard
    passes against a real broker socket (primary now carries the same
    code overlay — this is the restart-at-risk path).
    """
    import yaml

    roster_yaml = tmp_path / "demo-roster.yaml"
    roster_yaml.write_text(
        "symbols: [EURUSD]\n"
        f"account: '{ACCT_SECOND}'\n"
        "broker_socket: ''\n")
    roster_cfg = yaml.safe_load(roster_yaml.read_text()) or {}
    # the runner's exact yaml->config seam (run_wave5_paper_demo.py)
    account = (str(roster_cfg.get("account")
                   or roster_cfg.get("account_id") or "").strip() or None)

    from types import SimpleNamespace as _NS
    from adapters.ctrader.forward_test_engine import ForwardTestEngine

    server = _StatusThreadServer(tmp_path / "broker.sock",
                                 status_payload=_ok_status(ACCT_SECOND)).start()
    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._config = _NS(
        account=account, broker_socket=str(server.path),
        symbols=["EURUSD"], symbol=None, symbol_lot_sizes=None)
    engine._market_feed = None
    engine._kill_switch = None          # set_kill_switch(None) is a no-op
    engine._position_monitor = None     # guarded: monitor rewire skipped
    engine._ladder = None               # guarded: ladder controller optional
    engine._ladder_amend_executor = None
    try:
        assert engine._resolve_broker_account_id() == ACCT_SECOND
        assert engine._start_broker_feed() is True
        feed = engine._market_feed
        assert feed.account_id == ACCT_SECOND
        assert server.subscribe_requests, "subscribe never attempted"
        assert server.subscribe_requests[0].get("account_id") == ACCT_SECOND
    finally:
        if engine._market_feed is not None:
            try:
                engine._market_feed.stop()
            except Exception:
                pass
        server.stop()
