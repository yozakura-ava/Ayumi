"""CB2 broker feed/order IPC tests (card d7776922).

Covers the card's acceptance criteria at the IPC level:

1. Two concurrent feed clients receive IDENTICAL bars (multiplexed fanout).
2. send-order routes on the single session and dispatches fill/reject back
   to the SUBMITTING client only (order round-trip VIA BROKER).
3. Broker restart → clients fail LOUD (on_disconnect), then RECOVER via
   automatic re-subscribe — with no zombie subscriptions on the broker.
4. Direct-connect grep: zero OpenApiSpotFeed references in the broker
   package or the migrated consumers.
"""

from __future__ import annotations

import json
import selectors
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ctrader_broker.client import BrokerClient, BrokerFeedClient, BrokerUnavailableError
from ctrader_broker.config import BrokerConfig
from ctrader_broker.feed_hub import FeedHub
from ctrader_broker.service import Components, run_broker


class FakeFeedSource:
    """Duck-typed event source: on_tick + register_callback + on_bar_closed.

    CB2 r2: exposes subscribed_symbol_names (like the real OpenApiSpotFeed)
    so symbol-attach verification passes for common test symbols; pass
    ``subscribed_symbols`` to constrain the live set."""

    DEFAULT_SUBSCRIBED = frozenset({"XAUUSD", "EURUSD", "GBPUSD"})

    def __init__(self, subscribed_symbols: set[str] | None = None) -> None:
        self._tick_cbs = []
        self._bar_cbs = []
        self._order_cbs: dict[str, list] = {}
        self._subscribed = (
            frozenset(subscribed_symbols) if subscribed_symbols is not None
            else self.DEFAULT_SUBSCRIBED
        )

    def subscribed_symbol_names(self):
        return self._subscribed

    def on_tick(self, fn) -> None:
        self._tick_cbs.append(fn)

    def on_bar_closed(self, fn) -> None:
        self._bar_cbs.append(fn)

    def register_callback(self, name, fn) -> None:
        self._order_cbs.setdefault(name, []).append(fn)

    def emit_tick(self, tick) -> None:
        for fn in self._tick_cbs:
            fn(tick)

    def emit_bar(self, bar_key, bar) -> None:
        for fn in self._bar_cbs:
            fn(bar_key, bar)

    def emit_order(self, name, order, *args, **kwargs) -> None:
        for fn in self._order_cbs.get(name, []):
            fn(order, *args, **kwargs)


class FakeSession:
    is_operational = True
    state = "authenticated"

    def connect(self) -> bool:
        return True

    def disconnect(self) -> None:
        pass


class FakeStore:
    def get(self):
        return type("C", (), {"account_id": 12345, "access_token": "x",
                              "expires_at": None})()


class FakeLifecycle:
    expires_at = None

    def ensure_valid(self):
        return "x"


def make_components(**kw) -> Components:
    return Components(
        credential_store=FakeStore(),
        token_lifecycle=FakeLifecycle(),
        session_factory=FakeSession,
        order_submit_fn=kw.get("order_submit_fn"),
        feed_source=kw.get("feed_source"),
        app_auth_fn=kw.get("app_auth_fn"),
    )


class BrokerProcess:
    """Run run_broker on a thread with a real IPC loop (bounded poll)."""

    def __init__(self, tmp_path: Path, **kw) -> None:
        self.socket = tmp_path / "broker.sock"
        self.config = BrokerConfig(
            root=tmp_path,
            socket_path=self.socket,
            watch_interval_s=3600.0,
            token_check_interval_s=3600.0,
            positions_push_interval_s=0.2,
        )
        self.components = make_components(**kw)
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.stop = threading.Event()
        self.thread = threading.Thread(
            target=run_broker,
            args=(self.config, self.components),
            kwargs={"stop_event": self.stop},
            daemon=True,
        )
        self.thread.start()
        deadline = time.time() + 5
        while time.time() < deadline:
            if self.socket.exists():
                return
            time.sleep(0.02)
        raise AssertionError("broker did not open its socket in 5s")

    def stop_broker(self) -> None:
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=5)

    def wait_session_up(self, client: BrokerClient, timeout: float = 5.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if client.status().get("connected"):
                    return
            except Exception:
                pass
            time.sleep(0.05)
        raise AssertionError("broker session never became connected")


class Collector:
    """Thread-safe event sink for one feed client."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.lock = threading.Lock()
        self.disconnected = threading.Event()
        self.reconnected = threading.Event()

    def on_event(self, event: str, data: dict) -> None:
        with self.lock:
            self.events.append((event, data))

    def bars(self, symbol: str | None = None) -> list[dict]:
        with self.lock:
            return [d for e, d in self.events
                    if e == "bar" and (symbol is None or d.get("symbol") == symbol)]

    def orders(self) -> list[dict]:
        with self.lock:
            return [d for e, d in self.events if e == "order"]


def make_feed_client(sock) -> tuple[BrokerFeedClient, Collector]:
    col = Collector()
    client = BrokerFeedClient(
        sock,
        timeout_s=2.0,
        reconnect_delay_s=0.1,
        on_event=col.on_event,
        on_disconnect=lambda reason: col.disconnected.set(),
        on_reconnect=lambda result: col.reconnected.set(),
    )
    return client, col


# ── AC-1: two concurrent clients receive identical bars ─────────────────────


def test_two_clients_identical_bars(tmp_path) -> None:
    feed = FakeFeedSource()
    broker = BrokerProcess(tmp_path, feed_source=feed)
    broker.start()
    try:
        broker.wait_session_up(BrokerClient(broker.socket))
        c1, col1 = make_feed_client(broker.socket)
        c2, col2 = make_feed_client(broker.socket)
        r1 = c1.subscribe(["bar", "tick"], ["XAUUSD"])
        r2 = c2.subscribe(["bar"], ["XAUUSD"])
        assert r1["channels"] == ["bar", "tick"] and r2["client_id"] != r1["client_id"]

        for i in range(5):
            feed.emit_bar("XAUUSD:M1", {"symbol": "XAUUSD", "timeframe": "M1",
                                        "close": 2000.0 + i})
        deadline = time.time() + 5
        while time.time() < deadline and (len(col1.bars()) < 5 or len(col2.bars()) < 5):
            time.sleep(0.02)
        b1, b2 = col1.bars(), col2.bars()
        assert len(b1) == 5 and len(b2) == 5
        assert b1 == b2, "two concurrent feed clients must receive identical bars"
        c1.close()
        c2.close()
    finally:
        broker.stop_broker()


def test_subscribe_requires_connected_session(tmp_path) -> None:
    # Session factory that never becomes operational → subscribe fails closed
    # with E_NOT_CONNECTED (session-STATE error — transient, retry later;
    # CB2 r2 rin M1: distinct from request-shape errors).
    from ctrader_broker.errors import BrokerProtocolError as _BPE
    from ctrader_broker.protocol import E_NOT_CONNECTED as _E_NC
    class DeadSession:
        is_operational = False

        def connect(self) -> bool:
            return False

        def disconnect(self) -> None:
            pass

    def dead_factory() -> DeadSession:
        return DeadSession()

    comps = Components(
        credential_store=FakeStore(),
        token_lifecycle=FakeLifecycle(),
        session_factory=dead_factory,
    )
    broker = BrokerProcess.__new__(BrokerProcess)
    broker.socket = tmp_path / "b.sock"
    broker.config = BrokerConfig(
        root=tmp_path, socket_path=broker.socket,
        watch_interval_s=3600.0, token_check_interval_s=3600.0,
    )
    broker.components = comps
    broker.start()
    try:
        c, _ = make_feed_client(broker.socket)
        with pytest.raises(_BPE) as excinfo:
            # BrokerProtocolError (E_NOT_CONNECTED) — loud, no zombie sub.
            c.subscribe(["bar"], ["XAUUSD"])
        assert excinfo.value.error_code == _E_NC
        c.close()
    finally:
        broker.stop_broker()


def test_subscribe_shape_errors_are_bad_request(tmp_path) -> None:
    """CB2 r2 (rin M1): request-SHAPE validation failures must surface as
    E_BAD_REQUEST on the wire — NOT E_NOT_CONNECTED — so consumers can
    tell "fix the request" (exit 2) from "session down, retry later"
    (exit 3), even while the session is healthy."""
    from ctrader_broker.errors import BrokerProtocolError
    from ctrader_broker.protocol import E_BAD_REQUEST, E_NOT_CONNECTED

    broker = BrokerProcess(tmp_path, feed_source=FakeFeedSource())
    broker.start()
    try:
        bclient = BrokerClient(broker.socket)
        broker.wait_session_up(bclient)
        c, _ = make_feed_client(broker.socket)
        for bad_params in (
            {"channels": []},                            # missing channels
            {"channels": ["nonsense"]},                  # unknown channel
            {"channels": ["bar"], "symbols": "XAUUSD"},  # symbols not a list
        ):
            resp = _wire_request(broker.socket, "subscribe-feed", bad_params)
            assert resp["ok"] is False, f"{bad_params} must be refused"
            assert resp["error"]["code"] == E_BAD_REQUEST, (
                f"{bad_params}: shape errors must be E_BAD_REQUEST, got "
                f"{resp['error']['code']}"
            )
            assert resp["error"]["code"] != E_NOT_CONNECTED
        c.close()
    finally:
        broker.stop_broker()


def _wire_request(sock, method: str, params: dict, *, req_id: str = "tw") -> dict:
    """Raw one-shot request helper — returns the FULL decoded envelope
    (not just the result) so tests can assert exact wire error codes."""
    import socket as _socket
    import ctrader_broker.protocol as proto
    frame = proto.encode_request(method, params, req_id=req_id)
    with _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM) as s:
        s.settimeout(2.0)
        s.connect(str(sock))
        s.sendall(frame)
        buf = bytearray()
        while b"\n" not in buf:
            buf.extend(s.recv(65536))
    import json as _json
    return _json.loads(bytes(buf.split(b"\n")[0]).decode())


def test_subscribe_symbol_attach_verification_loud(tmp_path) -> None:
    """CB2 r2 (rin M2, card 003367a8): unsupported or unverifiable symbols
    must fail the subscription LOUDLY (E_BAD_REQUEST) — never a silent
    zero-bar stream."""
    from ctrader_broker.protocol import E_BAD_REQUEST

    class VerifiedFeed(FakeFeedSource):
        def __init__(self):
            super().__init__(subscribed_symbols={"XAUUSD", "EURUSD"})

    class UnverifiableFeed(FakeFeedSource):
        def subscribed_symbol_names(self):
            raise AttributeError("no live subscription set")

    for name, feed_source, symbols, expect_ok in (
        ("supported", VerifiedFeed(), ["XAUUSD"], True),
        ("unsupported", VerifiedFeed(), ["BADSYM"], False),
        ("unverifiable", UnverifiableFeed(), ["XAUUSD"], False),
    ):
        d = tmp_path / f"attach-{name}"
        d.mkdir()
        broker = BrokerProcess(d, feed_source=feed_source)
        broker.start()
        try:
            broker.wait_session_up(BrokerClient(broker.socket))
            resp = _wire_request(
                broker.socket, "subscribe-feed", {"channels": ["bar"], "symbols": symbols}
            )
            if expect_ok:
                assert resp["ok"] is True and resp["result"]["symbols"] == ["XAUUSD"]
            else:
                assert resp["ok"] is False
                assert resp["error"]["code"] == E_BAD_REQUEST, resp
        finally:
            broker.stop_broker()


# ── AC-2: send-order round-trip VIA BROKER ──────────────────────────────────


def test_send_order_fill_routed_to_submitter(tmp_path) -> None:
    feed = FakeFeedSource()
    orders: list[dict] = []

    def submit(session, account_id, params) -> dict:
        orders.append(dict(params))
        return {"order_id": f"ord-{len(orders)}", "status": "submitted",
                "accepted": True, "symbol": params["symbol"]}

    broker = BrokerProcess(tmp_path, feed_source=feed, order_submit_fn=submit)
    broker.start()
    try:
        bclient = BrokerClient(broker.socket)
        broker.wait_session_up(bclient)

        ca, cola = make_feed_client(broker.socket)
        cb, colb = make_feed_client(broker.socket)
        ca.subscribe(["order"], [])
        cb.subscribe(["order"], [])

        ack = ca.send_order({"symbol": "XAUUSD", "side": "buy", "type": "market",
                             "volume_lots": 0.01, "comment": "cb2-test"})
        assert ack["accepted"] is True and ack["order_id"] == "ord-1"
        # RiskAuthority stays consumer-side: broker saw the raw params only.
        assert orders[0]["volume_lots"] == 0.01

        # Fill event → ONLY the submitting client.
        feed.emit_order("on_order_filled",
                        type("O", (), {"order_id": "ord-1", "status": "filled",
                                       "position_id": 777, "filled_price": 2001.5})())
        deadline = time.time() + 3
        while time.time() < deadline and not cola.orders():
            time.sleep(0.02)
        fills = cola.orders()
        assert len(fills) == 1 and fills[0]["kind"] == "filled"
        assert fills[0]["position_id"] == 777
        assert colb.orders() == [], "fill must NOT leak to other subscribers"

        # Rejection routed the same way (a fresh order — the fill above
        # consumed ord-1's route, as fill/reject are mutually exclusive).
        ack2 = ca.send_order({"symbol": "XAUUSD", "side": "sell", "type": "market",
                              "volume_lots": 0.01})
        assert ack2["order_id"] == "ord-2"
        feed.emit_order("on_order_rejected",
                        type("O", (), {"order_id": "ord-2", "status": "rejected"})(),
                        reason="insufficient margin")
        deadline = time.time() + 3
        while time.time() < deadline and len(cola.orders()) < 2:
            time.sleep(0.02)
        assert cola.orders()[1]["kind"] == "rejected"
        ca.close()
        cb.close()
    finally:
        broker.stop_broker()


def test_send_order_validation_fails_loud(tmp_path) -> None:
    """CB2 r2 (rin M1): order SHAPE errors must be E_BAD_REQUEST on the
    wire — not E_NOT_CONNECTED — so consumers fix the request instead of
    retry-looping."""
    from ctrader_broker.protocol import E_BAD_REQUEST

    def submit(session, account_id, params) -> dict:  # pragma: no cover
        raise AssertionError("must not be called for invalid orders")

    broker = BrokerProcess(tmp_path, order_submit_fn=submit)
    broker.start()
    try:
        bclient = BrokerClient(broker.socket)
        broker.wait_session_up(bclient)
        c, _ = make_feed_client(broker.socket)
        c.subscribe(["order"], [])
        for bad_params in (
            {"symbol": "", "side": "buy", "volume_lots": 0.01},
            {"symbol": "XAUUSD", "side": "buy", "volume_lots": -1},
            {"action": "close", "position_id": 0},
            {"action": "amend"},  # invalid action
        ):
            resp = _wire_request(broker.socket, "send-order", bad_params)
            assert resp["ok"] is False
            assert resp["error"]["code"] == E_BAD_REQUEST, (
                f"{bad_params}: got {resp['error']['code']}"
            )
        c.close()
    finally:
        broker.stop_broker()


def test_ipc_broadcast_off_loop_thread_raises(tmp_path) -> None:
    """CB2 r2 (rin M3 guard): a producer thread calling ipc.broadcast
    directly must fail LOUDLY — never silently race the selector (which
    would strand outbox frames or drop healthy clients)."""
    from ctrader_broker.errors import BrokerError
    from ctrader_broker.ipc import BrokerIPCServer

    def noop_dispatch(method, params, client_id):
        return {}

    srv = BrokerIPCServer(tmp_path / "g.sock", noop_dispatch)
    srv.start()
    try:
        errors: list[Exception] = []

        def foreign_broadcast():
            try:
                srv.broadcast(b"frame\n", [])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t = threading.Thread(target=foreign_broadcast)
        t.start()
        t.join(2)
        assert errors, "off-loop broadcast must raise (loud M3 guard)"
        assert "supervisor loop" in str(errors[0])
    finally:
        srv.close()


# ── AC-5: broker restart → loud disconnect, then recovery, no zombies ──────


def test_broker_restart_loud_disconnect_then_recover(tmp_path) -> None:
    feed = FakeFeedSource()
    broker = BrokerProcess(tmp_path, feed_source=feed)
    broker.start()
    c, col = make_feed_client(broker.socket)
    c.subscribe(["bar"], ["XAUUSD"])
    feed.emit_bar("XAUUSD:M1", {"symbol": "XAUUSD", "timeframe": "M1", "close": 1})
    deadline = time.time() + 3
    while time.time() < deadline and not col.bars():
        time.sleep(0.02)
    assert len(col.bars()) == 1

    # Kill the broker: the client MUST see a loud disconnect.
    broker.stop_broker()
    assert col.disconnected.wait(timeout=5), "client must fail LOUD on broker death"

    # Broker comes back (systemd restart path).
    broker2 = BrokerProcess(tmp_path, feed_source=feed)
    broker2.start()
    try:
        # The client auto-reconnects and RE-SUBSCRIBES.
        assert col.reconnected.wait(timeout=10), "client must recover after broker restart"
        feed.emit_bar("XAUUSD:M1", {"symbol": "XAUUSD", "timeframe": "M1", "close": 2})
        deadline = time.time() + 5
        while time.time() < deadline and len(col.bars()) < 2:
            time.sleep(0.02)
        assert len(col.bars()) == 2, "recovered client receives post-restart bars"

        # No zombie subscriptions: exactly ONE live connection — the
        # fresh re-subscription (the pre-restart one died with broker1).
        deadline = time.time() + 5
        n = None
        while time.time() < deadline:
            n = status_subs(broker2.socket)
            if n == 1:
                break
            time.sleep(0.05)
        assert n == 1, f"expected exactly 1 live client after recovery, got {n}"
    finally:
        c.close()
        broker2.stop_broker()


def test_disconnect_wakes_inflight_request_without_timeout() -> None:
    """A dead connection must fail an in-flight request immediately."""
    import queue as _queue
    import socket as _socket

    client = BrokerFeedClient(timeout_s=30.0, reconnect_delay_s=30.0)
    left, right = _socket.socketpair()
    client._sock = left
    client._closing = True
    reply_q: _queue.Queue = _queue.Queue(maxsize=1)
    with client._lock:
        client._pending["fc-midflight"] = reply_q
        client._pending_methods["fc-midflight"] = "send-order"
    client._handle_disconnect()
    with pytest.raises(BrokerUnavailableError, match="not replayed"):
        raise reply_q.get_nowait()
    right.close()


def test_client_drop_clears_subscriptions_no_zombies(tmp_path) -> None:
    """Hard disconnect (no close handshake) must leave zero subscriptions."""
    feed = FakeFeedSource()
    broker = BrokerProcess(tmp_path, feed_source=feed)
    broker.start()
    try:
        c, col = make_feed_client(broker.socket)
        c.subscribe(["bar"], ["XAUUSD"])
        deadline = time.time() + 3
        while time.time() < deadline and status_subs(broker.socket) is None:
            time.sleep(0.02)
        feed.emit_bar("XAUUSD:M1", {"symbol": "XAUUSD", "timeframe": "M1", "close": 5})
        deadline = time.time() + 3
        while time.time() < deadline and not col.bars():
            time.sleep(0.02)
        assert col.bars(), "initial bar never delivered (pre-crash sanity)"
        # Kill the socket underneath (simulated crash) — reader notices and
        # the broker drops the dead connection (hub.drop clears the sub).
        assert c._sock is not None
        c._sock.close()
        # The client auto-recovers; once reconnected, exactly ONE live
        # connection must exist — the pre-crash subscription is GONE.
        deadline = time.time() + 5
        n = None
        while time.time() < deadline:
            n = status_subs(broker.socket)
            if n == 1 and col.reconnected.is_set():
                break
            time.sleep(0.05)
        assert n == 1, f"zombie subscription after crash (live clients={n})"
        # Prove the surviving subscription is the FRESH one: bars still flow.
        feed.emit_bar("XAUUSD:M1", {"symbol": "XAUUSD", "timeframe": "M1", "close": 9})
        deadline = time.time() + 3
        while time.time() < deadline and not col.bars():
            time.sleep(0.02)
        assert col.bars(), "recovered client not receiving bars"
        c.close()
    finally:
        broker.stop_broker()


def status_subs(sock) -> int | None:
    """Hub-tracked live feed subscribers (excludes the status requester's
    own short-lived connection, unlike ipc.clients_connected)."""
    try:
        return BrokerClient(sock).status()["feed"]["subscribers"]
    except Exception:
        return None


# ── AC-4: direct-connect grep — broker package + migrated consumers ────────


def test_no_direct_connect_outside_broker() -> None:
    """CB2 r2 (rin L4): NON-EVADABLE grep — every reference to the direct-
    connect feed class OR its module path in the migrated scope is a
    failure. The previous filter excluded lines mentioning
    `open_api_spot_feed`, so a direct `from adapters.ctrader.
    open_api_spot_feed import OpenApiSpotFeed` would have passed."""
    repo = Path(__file__).resolve().parents[3]
    targets = [
        "src/forex_bot/ctrader_broker",
        "scripts/ctrader_credential_probe.py",
        "scripts/verify_demo_execution.py",
        "src/forex_bot/storage/market_duckdb_writer.py",
    ]
    for target in targets:
        for pattern in ("OpenApiSpotFeed", "open_api_spot_feed"):
            result = subprocess.run(
                ["grep", "-rn", pattern, target],
                cwd=repo, capture_output=True, text=True,
            )
            hits = [
                line for line in result.stdout.splitlines()
                if "test_no_direct_connect" not in line  # this test's own name only
            ]
            assert not hits, (
                f"direct-connect reference {pattern!r} leaked in {target}:\n"
                + "\n".join(hits)
            )


def test_poll_services_read_and_write_readiness_together(tmp_path, monkeypatch) -> None:
    """A continuously fed bar+tick client must not starve its READ path."""
    from ctrader_broker.ipc import BrokerIPCServer

    server = BrokerIPCServer(tmp_path / "feed.sock", lambda *_args: {})
    listener_sock = object()
    client_sock = object()
    server._server = listener_sock
    listener_key = SimpleNamespace(fileobj=listener_sock)
    client_key = SimpleNamespace(fileobj=client_sock)
    calls = []
    monkeypatch.setattr(
        server._selector,
        "select",
        lambda _timeout: [
            (listener_key, selectors.EVENT_READ),
            (client_key, selectors.EVENT_READ | selectors.EVENT_WRITE),
        ],
    )
    monkeypatch.setattr(server, "_accept", lambda: calls.append(("accept", listener_sock)))
    monkeypatch.setattr(server, "_readable", lambda sock: calls.append(("read", sock)))
    monkeypatch.setattr(server, "_flush_outbox", lambda sock: calls.append(("write", sock)))

    server.poll(timeout=0)
    assert calls == [
        ("accept", listener_sock),
        ("read", client_sock),
        ("write", client_sock),
    ]


def test_concurrent_order_routes_are_not_lost_between_clients(tmp_path) -> None:
    """Concurrent worker registration must preserve every client route."""
    count = 4
    feed = FakeFeedSource()
    ready = threading.Barrier(count)
    clients = []
    collectors = []

    def submit(_session, _account, params):
        order_id = f"concurrent-{params['comment']}"
        params["_route_order"](order_id)
        ready.wait(timeout=3)
        feed.emit_order("on_order_filled", SimpleNamespace(
            order_id=order_id, position_id=1, filled_price=2000.0,
            status="filled", reason="",
        ))
        return {"order_id": order_id, "status": "filled", "accepted": True}

    broker = BrokerProcess(tmp_path, feed_source=feed, order_submit_fn=submit)
    broker.start()
    try:
        for _ in range(count):
            client, collector = make_feed_client(broker.socket)
            client.subscribe(["order"], ["XAUUSD"])
            clients.append(client)
            collectors.append(collector)
        results: list[dict] = []
        threads = [threading.Thread(
            target=lambda i=i: results.append(clients[i].send_order({
                "symbol": "XAUUSD", "side": "buy", "volume_lots": 0.1,
                "comment": str(i),
            })), daemon=True,
        ) for i in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=4)
            assert not thread.is_alive(), "concurrent order submit did not finish"
        assert len(results) == count
        deadline = time.time() + 2
        while time.time() < deadline and any(not c.orders() for c in collectors):
            time.sleep(0.01)
        assert [c.orders()[0]["order_id"] for c in collectors] == [
            f"concurrent-{i}" for i in range(count)
        ]
    finally:
        for client in clients:
            client.close()
        broker.stop_broker()


@pytest.mark.parametrize("returns_no_id", [False, True])
def test_failed_submit_removes_provisional_order_route(tmp_path, returns_no_id) -> None:
    """Exception and no-ID verdicts must not leave zombie routes."""
    def submit(_session, _account, params):
        params["_route_order"]("provisional-only")
        if returns_no_id:
            return {"status": "rejected", "accepted": False}
        raise RuntimeError("synthetic submit failure")

    broker = BrokerProcess(tmp_path, order_submit_fn=submit)
    broker.start()
    try:
        client = BrokerClient(broker.socket)
        broker.wait_session_up(client)
        with pytest.raises(Exception):
            client.send_order({"symbol": "XAUUSD", "side": "buy", "volume_lots": 0.1})
        assert client.status()["feed"]["pending_order_routes"] == 0
    finally:
        broker.stop_broker()


# ── Protocol-level units ────────────────────────────────────────────────────


def test_event_frame_roundtrip() -> None:
    from ctrader_broker import protocol
    frame = protocol.encode_event("bar", {"symbol": "XAUUSD", "close": 1.0})
    obj = json.loads(frame.decode())
    assert protocol.looks_like_event(obj)
    assert obj["event"] == "bar" and obj["data"]["symbol"] == "XAUUSD"
    # Responses are NOT events.
    resp = json.loads(protocol.encode_response_ok({"a": 1}).decode())
    assert not protocol.looks_like_event(resp)


def test_hub_drop_clears_order_routes() -> None:
    sent: list[tuple[bytes, list[int]]] = []
    hub = FeedHub(broadcast_fn=lambda frame, cids: sent.append((frame, cids)) or len(cids))
    hub.subscribe(1, ["order"], [])
    hub.route_order("o1", 1)
    hub.emit_order_event("o1", "filled", {"status": "filled"})
    assert len(sent) == 1
    hub.route_order("o2", 1)
    hub.drop(1)
    assert hub.emit_order_event("o2", "filled", {}) is False  # no route after drop
    assert hub.pending_order_routes() == 0


def test_hub_fanout_symbol_filtering() -> None:
    got: list[tuple[bytes, list[int]]] = []
    hub = FeedHub(broadcast_fn=lambda frame, cids: got.append((frame, cids)) or len(cids))
    hub.subscribe(1, ["bar"], ["XAUUSD"])
    hub.subscribe(2, ["bar"], ["EURUSD"])
    hub.fanout("bar", {"close": 1}, symbol="XAUUSD")
    assert got[-1][1] == [1]
    n_before = len(got)
    hub.fanout("tick", {"symbol": "BTCUSD"}, symbol="BTCUSD")
    assert len(got) == n_before, "unrelated symbol fans to nobody (no broadcast)"


# ── card b761beaf: LIMIT order surface on the IPC order path ────────────────


class CapturingOrderSession(FakeSession):
    """FakeSession + a capturing send_order (the fn duck_order_submit
    routes to). Class-level so the test can read calls after the broker
    thread created the instance."""

    calls: list[dict] = []

    def send_order(self, symbol, side, type, volume_lots, **kw):  # noqa: A002
        CapturingOrderSession.calls.append(
            {"symbol": symbol, "side": side, "type": type,
             "volume_lots": volume_lots, **kw}
        )
        # NOTE: the ``type`` param shadows the builtin here — build the
        # order shim via SimpleNamespace, never type(...).
        return SimpleNamespace(order_id=f"cap-{len(CapturingOrderSession.calls)}",
                               status="submitted")


def _broker_with_duck_submit(tmp_path) -> BrokerProcess:
    from ctrader_broker.service import duck_order_submit
    broker = BrokerProcess.__new__(BrokerProcess)
    broker.socket = tmp_path / "limit.sock"
    broker.config = BrokerConfig(
        root=tmp_path, socket_path=broker.socket,
        watch_interval_s=3600.0, token_check_interval_s=3600.0,
    )
    broker.components = Components(
        credential_store=FakeStore(),
        token_lifecycle=FakeLifecycle(),
        session_factory=CapturingOrderSession,
        order_submit_fn=duck_order_submit,
        feed_source=FakeFeedSource(),
    )
    return broker


def test_send_order_limit_price_forwarded_to_session_fn(tmp_path) -> None:
    """card b761beaf test 1a: type=limit + price reaches the session fn
    with price forwarded (plus inline sl/tp)."""
    from ctrader_broker.service import duck_order_submit  # noqa: F401 — wired below
    CapturingOrderSession.calls.clear()
    broker = _broker_with_duck_submit(tmp_path)
    broker.start()
    try:
        bclient = BrokerClient(broker.socket)
        broker.wait_session_up(bclient)
        c, _ = make_feed_client(broker.socket)
        c.subscribe(["order"], [])
        ack = c.send_order({"symbol": "EURUSD", "side": "buy", "type": "limit",
                            "volume_lots": 0.01, "price": 1.0855,
                            "sl": 1.08, "tp": 1.09, "comment": "b761beaf"})
        assert ack["accepted"] is True, ack
        assert CapturingOrderSession.calls, "limit order never reached the session fn"
        call = CapturingOrderSession.calls[-1]
        assert call["type"] == "limit"
        assert call["price"] == 1.0855
        assert call["sl"] == 1.08 and call["tp"] == 1.09
        assert call["volume_lots"] == 0.01
        c.close()
    finally:
        broker.stop_broker()
        CapturingOrderSession.calls.clear()


def test_send_order_limit_without_price_is_bad_request(tmp_path) -> None:
    """card b761beaf test 1b: type=limit without price → E_BAD_REQUEST."""
    from ctrader_broker.protocol import E_BAD_REQUEST
    broker = _broker_with_duck_submit(tmp_path)
    broker.start()
    try:
        bclient = BrokerClient(broker.socket)
        broker.wait_session_up(bclient)
        c, _ = make_feed_client(broker.socket)
        resp = _wire_request(broker.socket, "send-order",
                             {"symbol": "EURUSD", "side": "buy",
                              "type": "limit", "volume_lots": 0.01})
        assert resp["ok"] is False
        assert resp["error"]["code"] == E_BAD_REQUEST, resp
        c.close()
    finally:
        broker.stop_broker()


def test_send_order_stop_type_is_bad_request(tmp_path) -> None:
    """card b761beaf test 1c: type=stop → E_BAD_REQUEST (surface is
    market+limit only)."""
    from ctrader_broker.protocol import E_BAD_REQUEST
    broker = _broker_with_duck_submit(tmp_path)
    broker.start()
    try:
        bclient = BrokerClient(broker.socket)
        broker.wait_session_up(bclient)
        c, _ = make_feed_client(broker.socket)
        resp = _wire_request(broker.socket, "send-order",
                             {"symbol": "EURUSD", "side": "buy", "type": "stop",
                              "volume_lots": 0.01, "price": 1.0855})
        assert resp["ok"] is False
        assert resp["error"]["code"] == E_BAD_REQUEST, resp
        c.close()
    finally:
        broker.stop_broker()


# ── Card 0b27abc1: duck_order_submit close branch ─────────────────────


class CloseCapSession:
    """Fake session exposing a capturing close_position (what the
    duck_order_submit close branch routes to) plus the callable open-order
    fn the routing loop requires (never called for close — asserted).
    r3: close_position also captures the forwarded ``symbol`` kwarg."""

    def __init__(self, result: dict | None = None) -> None:
        self.calls: list[tuple[int, float, str | None]] = []
        self.result = result if result is not None else {
            "order_id": "close-777", "status": "filled", "accepted": True,
            "position_id": 777, "filled_price": 2633.2, "reason": "",
        }

    def send_order(self, symbol, side, type, volume_lots, **kw):  # noqa: A002
        raise AssertionError("close branch must not call the open-order fn")

    def close_position(self, position_id, volume_lots, *, symbol=None):
        self.calls.append((position_id, volume_lots, symbol))
        return self.result


def test_duck_close_volume_is_required() -> None:
    """card 0b27abc1: missing/zero/negative/non-numeric volume →
    BrokerBadRequestError; the silent 0.01 partial-close default is dead."""
    from ctrader_broker.errors import BrokerBadRequestError
    from ctrader_broker.service import duck_order_submit

    session = CloseCapSession()
    for bad_params in (
        {"action": "close", "position_id": 777},                     # missing
        {"action": "close", "position_id": 777, "volume_lots": 0},   # zero
        {"action": "close", "position_id": 777, "volume_lots": -0.01},
        {"action": "close", "position_id": 777, "volume_lots": "0.01"},  # non-numeric
        {"action": "close", "position_id": 777, "volume_lots": None},
    ):
        with pytest.raises(BrokerBadRequestError) as exc:
            duck_order_submit(session, 12345, bad_params)
        assert "close requires explicit positive volume_lots" in str(exc.value)
    assert session.calls == [], "rejected volume must never reach the session"


def test_duck_close_volume_forwarded_and_accepted_from_dict() -> None:
    """card 0b27abc1: volume reaches the session fn untouched; accepted
    comes from the verdict dict's own field (never truthy-dict)."""
    from ctrader_broker.service import duck_order_submit

    session = CloseCapSession()  # accepted: True verdict
    result = duck_order_submit(
        session, 12345,
        {"action": "close", "position_id": 777, "volume_lots": 0.02},
    )
    assert session.calls == [(777, 0.02, None)], \
        "volume not forwarded verbatim (no symbol kwarg absent params.symbol)"
    assert result["accepted"] is True
    assert result["action"] == "close"
    assert result["position_id"] == 777
    assert result["status"] == "filled"
    assert result["reason"] == ""  # forwarded verbatim from the verdict dict

    # Rejected verdict dict → accepted False, status carried through.
    session2 = CloseCapSession(result={
        "order_id": "close-777", "status": "rejected", "accepted": False,
        "position_id": 777, "filled_price": None, "reason": "POSITION_NOT_FOUND: gone",
    })
    result2 = duck_order_submit(
        session2, 12345,
        {"action": "close", "position_id": 777, "volume_lots": 0.02},
    )
    assert result2["accepted"] is False
    assert result2["status"] == "rejected"


def test_duck_close_accepted_never_truthy_dict() -> None:
    """card 0b27abc1: a dict WITHOUT an accepted key is truthy as a
    mapping — accepted must still be False (read the field, not the dict)."""
    from ctrader_broker.service import duck_order_submit

    session = CloseCapSession(result={"order_id": "close-777", "status": "submitted"})
    result = duck_order_submit(
        session, 12345,
        {"action": "close", "position_id": 777, "volume_lots": 0.02},
    )
    assert result["accepted"] is False
    # None-safe reason: verdict dict without a reason key → envelope None.
    assert result["reason"] is None


def test_duck_close_forwards_symbol_and_reason() -> None:
    """card 0b27abc1 r3: params.symbol rides through to
    session.close_position as a keyword, and the verdict dict's reason is
    forwarded into the envelope (rejected closes must reach ops with
    their errorCode)."""
    from ctrader_broker.service import duck_order_submit

    session = CloseCapSession()
    result = duck_order_submit(
        session, 12345,
        {"action": "close", "position_id": 888, "volume_lots": 0.5,
         "symbol": "XAUUSD"},
    )
    assert session.calls == [(888, 0.5, "XAUUSD")], "symbol not forwarded"
    assert result["reason"] == ""

    session2 = CloseCapSession(result={
        "order_id": "close-777", "status": "rejected", "accepted": False,
        "position_id": 777, "filled_price": None,
        "reason": "TRADING_BAD_VOLUME: volume smaller than minimum",
    })
    result2 = duck_order_submit(
        session2, 12345,
        {"action": "close", "position_id": 777, "volume_lots": 0.02},
    )
    assert result2["accepted"] is False
    assert result2["status"] == "rejected"
    assert result2["reason"] == "TRADING_BAD_VOLUME: volume smaller than minimum"


def test_duck_close_non_dict_result_reason_is_none() -> None:
    """Non-dict verdict (bare-bool legacy session): envelope stays
    None-safe (reason None, accepted from the bool)."""
    from ctrader_broker.service import duck_order_submit

    class BoolCloserSession(CloseCapSession):
        def close_position(self, position_id, volume_lots, *, symbol=None):
            self.calls.append((position_id, volume_lots, symbol))
            return True

    session = BoolCloserSession()
    result = duck_order_submit(
        session, 12345,
        {"action": "close", "position_id": 777, "volume_lots": 0.02},
    )
    assert result["accepted"] is True
    assert result["reason"] is None


def test_duck_close_without_closer_still_loud() -> None:
    """card 0b27abc1: a session with an order fn but NO close_position
    callable keeps the loud break → BrokerNotConnectedError fall-through."""
    from ctrader_broker.errors import BrokerNotConnectedError
    from ctrader_broker.service import duck_order_submit

    class NoCloserSession:
        def send_order(self, symbol, side, type, volume_lots, **kw):  # noqa: A002
            raise AssertionError("must not be reached for close")

    with pytest.raises(BrokerNotConnectedError):
        duck_order_submit(
            NoCloserSession(), 12345,
            {"action": "close", "position_id": 777, "volume_lots": 0.01},
        )


# ── Card 121a3161: open-refusal reason surfacing ─────────────────


class _OpenVerdictSession:
    """Open-path session fn returning a canned verdict dict."""

    def __init__(self, verdict: dict) -> None:
        self.verdict = verdict

    def send_order(self, symbol, side, type, volume_lots, **kw):  # noqa: A002
        return dict(self.verdict)


def test_duck_open_rejection_carries_reason() -> None:
    """card 121a3161: a rejected open verdict surfaces accepted=False,
    status='rejected' and the broker's refusal reason code in the
    envelope (accepted-from-order-id previously reported refusals as
    accepted=True with the reason dropped)."""
    from ctrader_broker.service import duck_order_submit

    session = _OpenVerdictSession({
        "order_id": "co-abc123", "status": "rejected", "accepted": False,
        "position_id": None, "filled_price": None,
        "reason": "TRADING_BAD_STOPS: stopLoss out of range",
    })
    result = duck_order_submit(
        session, 12345,
        {"action": "open", "symbol": "EURUSD", "side": "buy",
         "type": "market", "volume_lots": 0.01},
    )
    assert result["accepted"] is False
    assert result["status"] == "rejected"
    assert result["reason"] == "TRADING_BAD_STOPS: stopLoss out of range"
    assert result["action"] == "open"
    assert result["symbol"] == "EURUSD"


def test_duck_open_accepted_verdict_unchanged() -> None:
    """card 121a3161: accepted verdict dicts keep their status and carry
    the verdict's own reason (e.g. indeterminate_* markers) — additive
    reason key must not change the acceptance semantics."""
    from ctrader_broker.service import duck_order_submit

    session = _OpenVerdictSession({
        "order_id": "co-ok1", "status": "filled", "accepted": True,
        "position_id": 305259568, "filled_price": 1.09634,
        "reason": "",
    })
    result = duck_order_submit(
        session, 12345,
        {"action": "open", "symbol": "EURUSD", "side": "buy",
         "type": "market", "volume_lots": 0.01},
    )
    assert result["accepted"] is True
    assert result["status"] == "filled"
    assert result["order_id"] == "co-ok1"
    assert result["reason"] == ""


def test_duck_open_rejection_logs_journal_line(caplog) -> None:
    """card 121a3161 AC: the refusal reason reaches the journal — a
    rejected open emits a broker log line naming symbol + reason."""
    import logging

    from ctrader_broker.service import duck_order_submit

    session = _OpenVerdictSession({
        "order_id": "co-abc123", "status": "rejected", "accepted": False,
        "position_id": None, "filled_price": None,
        "reason": "TRADING_BAD_VOLUME: below minimum",
    })
    with caplog.at_level(logging.WARNING,
                         logger="ctrader_broker.service"):
        result = duck_order_submit(
            session, 12345,
            {"action": "open", "symbol": "USDJPY", "side": "sell",
             "type": "market", "volume_lots": 0.01},
        )
    assert result["accepted"] is False
    warnings = [r for r in caplog.records
                if "send-order submit failed" in r.getMessage()]
    assert warnings, "no journal line for the open refusal"
    assert "USDJPY" in warnings[-1].getMessage()
    assert "TRADING_BAD_VOLUME" in warnings[-1].getMessage()


def test_duck_open_non_dict_result_stays_bool_semantics() -> None:
    """card 121a3161: legacy bare-object verdicts keep accepted-from-
    order-id semantics and a None-safe reason."""
    from ctrader_broker.service import duck_order_submit

    class LegacyObj:
        order_id = "bk-1"
        status = "submitted"

    class LegacySession:
        def send_order(self, symbol, side, type, volume_lots, **kw):  # noqa: A002
            return LegacyObj()

    result = duck_order_submit(
        LegacySession(), 12345,
        {"action": "open", "symbol": "EURUSD", "side": "buy",
         "type": "market", "volume_lots": 0.01},
    )
    assert result["accepted"] is True
    assert result["reason"] is None


# ── Card af0b0301: duck_order_submit intent_id plumbing ───────────────


class IntentCapSession:
    """Capturing open + close session fn for intent_id plumbing tests."""

    def __init__(self) -> None:
        self.open_calls: list[dict] = []
        self.close_calls: list[dict] = []

    def send_order(self, symbol, side, type, volume_lots, **kw):  # noqa: A002
        self.open_calls.append(
            {"symbol": symbol, "side": side, "type": type,
             "volume_lots": volume_lots, **kw}
        )
        return {"order_id": "bk-cap1", "status": "submitted",
                "accepted": True, "position_id": None,
                "filled_price": None,
                "reason": "indeterminate_no_execution_event"}

    def close_position(self, position_id, volume_lots, **kw):
        self.close_calls.append({"position_id": position_id,
                                 "volume_lots": volume_lots, **kw})
        return {"order_id": f"close-{position_id}", "status": "filled",
                "accepted": True, "position_id": position_id,
                "filled_price": 1.0, "reason": ""}


def test_duck_open_forwards_intent_id() -> None:
    """card af0b0301: params.intent_id reaches the session send_order as
    a keyword (the broker-side registry dedupes on it)."""
    from ctrader_broker.service import duck_order_submit

    session = IntentCapSession()
    result = duck_order_submit(
        session, 12345,
        {"action": "open", "symbol": "USDJPY", "side": "buy",
         "type": "market", "volume_lots": 0.01, "sl": 155.0, "tp": 156.0,
         "intent_id": "sig-abc123"},
    )
    assert session.open_calls, "order never reached the session fn"
    assert session.open_calls[-1]["intent_id"] == "sig-abc123"
    assert result["order_id"] == "bk-cap1"


def test_duck_open_without_intent_id_sends_no_kwarg() -> None:
    """Backward compat: params without intent_id must NOT add the keyword
    (legacy session fakes with positional-only surfaces keep working)."""
    from ctrader_broker.service import duck_order_submit

    session = IntentCapSession()
    duck_order_submit(
        session, 12345,
        {"action": "open", "symbol": "USDJPY", "side": "buy",
         "type": "market", "volume_lots": 0.01, "sl": 155.0, "tp": 156.0},
    )
    assert "intent_id" not in session.open_calls[-1]


def test_duck_open_intent_id_shape_errors() -> None:
    """card af0b0301: empty/blank/oversized intent_id → E_BAD_REQUEST,
    nothing reaches the session fn."""
    from ctrader_broker.errors import BrokerBadRequestError
    from ctrader_broker.service import duck_order_submit

    session = IntentCapSession()
    for bad in ("", "   ", "x" * 129):
        with pytest.raises(BrokerBadRequestError, match="intent_id"):
            duck_order_submit(
                session, 12345,
                {"action": "open", "symbol": "USDJPY", "side": "buy",
                 "type": "market", "volume_lots": 0.01, "sl": 155.0,
                 "tp": 156.0, "intent_id": bad},
            )
    assert session.open_calls == [], "bad intent_id must never route"


def test_duck_close_forwards_intent_id() -> None:
    """card af0b0301: close params.intent_id reaches the session
    close_position as a keyword."""
    from ctrader_broker.service import duck_order_submit

    session = IntentCapSession()
    result = duck_order_submit(
        session, 12345,
        {"action": "close", "position_id": 777, "volume_lots": 0.01,
         "intent_id": "close-intent-1"},
    )
    assert session.close_calls == [{"position_id": 777,
                                    "volume_lots": 0.01,
                                    "intent_id": "close-intent-1"}]
    assert result["position_id"] == 777


def test_duck_close_intent_id_shape_errors() -> None:
    """card af0b0301: close with empty/oversized intent_id →
    E_BAD_REQUEST, nothing reaches the session fn."""
    from ctrader_broker.errors import BrokerBadRequestError
    from ctrader_broker.service import duck_order_submit

    session = IntentCapSession()
    for bad in ("", "   ", "x" * 129):
        with pytest.raises(BrokerBadRequestError, match="intent_id"):
            duck_order_submit(
                session, 12345,
                {"action": "close", "position_id": 777,
                 "volume_lots": 0.01, "intent_id": bad},
            )
    assert session.close_calls == [], "bad intent_id must never route"


def test_send_order_does_not_starve_tick_fanout(tmp_path) -> None:
    verdict_ready = threading.Event()
    verdict_started = threading.Event()
    feed = FakeFeedSource()

    def submit(_session, _account, _params):
        verdict_started.set()
        assert verdict_ready.wait(3)
        return {"order_id": "slow-order", "status": "filled", "accepted": True}

    broker = BrokerProcess(tmp_path, feed_source=feed, order_submit_fn=submit)
    broker.start()
    order_client, col = make_feed_client(broker.socket)
    order_client.subscribe(["tick", "order"], ["XAUUSD"])
    result: list[dict] = []
    request = threading.Thread(target=lambda: result.append(order_client.send_order({
        "symbol": "XAUUSD", "side": "sell", "volume_lots": 0.1,
        "sl": 2010.0, "tp": 1990.0,
    }, timeout_s=3.0)), daemon=True)
    request.start()
    try:
        assert verdict_started.wait(2)
        feed.emit_tick({"symbol": "XAUUSD", "bid": 2000.0, "ask": 2000.1})
        deadline = time.time() + 2
        while time.time() < deadline and not col.events:
            time.sleep(0.01)
        assert any(event == "tick" for event, _ in col.events)
    finally:
        verdict_ready.set()
        request.join(timeout=3)
        order_client.close()
        broker.stop_broker()
    assert result and result[0]["accepted"] is True


def test_worker_order_reply_preserves_request_id(tmp_path) -> None:
    def submit(_session, _account, _params):
        return {"order_id": "worker-order", "status": "filled", "accepted": True}

    broker = BrokerProcess(tmp_path, order_submit_fn=submit)
    broker.start()
    try:
        response = _wire_request(
            broker.socket,
            "send-order",
            {"symbol": "XAUUSD", "side": "buy", "volume_lots": 0.1,
             "sl": 1990.0, "tp": 2010.0},
            req_id="fc-worker-42",
        )
        assert response["id"] == "fc-worker-42"
        assert response["ok"] is True
        assert response["result"]["order_id"] == "worker-order"
    finally:
        broker.stop_broker()


def test_fast_fill_is_attributed_before_submit_returns(tmp_path) -> None:
    feed = FakeFeedSource()
    submitted = threading.Event()

    def submit(_session, _account, params):
        params["_route_order"]("fast-order")
        feed.emit_order("on_order_filled", SimpleNamespace(
            order_id="fast-order", position_id=7, filled_price=2000.0,
            status="filled", reason="",
        ))
        submitted.set()
        return {"order_id": "fast-order", "status": "filled", "accepted": True}

    broker = BrokerProcess(tmp_path, feed_source=feed, order_submit_fn=submit)
    broker.start()
    client, col = make_feed_client(broker.socket)
    try:
        client.subscribe(["order"], ["XAUUSD"])
        ack = client.send_order({"symbol": "XAUUSD", "side": "sell",
                                 "volume_lots": 0.1, "sl": 2010.0, "tp": 1990.0})
        assert submitted.is_set() and ack["accepted"] is True
        deadline = time.time() + 2
        while time.time() < deadline and not col.orders():
            time.sleep(0.01)
        orders = col.orders()
        assert orders and orders[0]["order_id"] == "fast-order"
    finally:
        client.close()
        broker.stop_broker()
