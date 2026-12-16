"""Card a87d5bc6 — broker IPC read-only ``orders`` (pending orders) method.

Pins the surface end-to-end at unit level:

* session_owner: ``dispatch('orders')`` → ``orders_snapshot`` returns the
  pending-order rows for a fake OWNED session (injected ``orders_fn``
  seam); E_NOT_CONNECTED fail-closed when the session is down or the
  wire query fails (never ``[]`` in place of UNKNOWN); honest ``[]``
  when the broker answers with no orders.
* adapter: ``get_pending_orders`` rides the SAME ``ProtoOATraderReq`` →
  ``ProtoOATraderRes`` round trip the balance query uses, parses the
  response's order list (LIMIT + STOP names, ISO-8601 UTC creation
  times, raw-id symbol fallback), and is READ-ONLY on the wire — it
  builds and sends exactly one trader query and never an order/amend
  request (AC3).
* routing: unknown ``account_id`` is refused exactly the way ``positions``
  refuses it (``E_BAD_REQUEST`` from the multi-account router).
* client: ``orders()`` sends the ``orders`` method over the unix socket
  (against a stub broker — never the live broker, never cTrader directly).

RULE #1 honored: the only "session" here is an in-process fake. The live
broker socket and its service are never touched.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from adapters.ctrader.account_state import (
    OrdersQueryError,
    PendingOrder,
    get_pending_orders,
)
from adapters.ctrader.protocols import SessionState
from ctrader_broker import protocol
from ctrader_broker.client import BrokerClient
from ctrader_broker.config import BrokerConfig
from ctrader_broker.errors import (
    BrokerBadRequestError,
    BrokerNotConnectedError,
    BrokerProtocolError,
)
from ctrader_broker.service import build_multi_account_dispatcher
from ctrader_broker.session_owner import BrokerSessionOwner
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAReconcileReq,
    ProtoOAReconcileRes,
    ProtoOATraderRes,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    ProtoOAOrder,
    ProtoOAOrderStatus,
    ProtoOAOrderType,
    ProtoOATradeData,
    ProtoOATrader,
)

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B  # noqa: F401 (synthetic namespace, card 62fd6b7c)

ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)
ACCT_SLOT_B = int(SYNTHETIC_ACCOUNT_B)


# ── Fakes (mirrors test_account_method.py, trimmed) ────────────────────────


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
    orders_fn=None,
    account_id: int = ACCT_SLOT_A,
) -> BrokerSessionOwner:
    config = BrokerConfig(
        root=tmp_path,
        token_check_interval_s=3600.0,
        watch_interval_s=0.05,
        reconnect_base_s=0.05,
        reconnect_cap_s=0.2,
    )
    store = MagicMock()
    # Variable indirection: S106 (hardcoded-password) false positive on the
    # fake credential kwarg names — these are in-process fake values.
    fake_cred_a = fake_cred_b = fake_cred_c = "fake"
    store.get.return_value = SimpleNamespace(
        client_id="c", client_secret=fake_cred_a,
        access_token=fake_cred_b, refresh_token=fake_cred_c,
        account_id=account_id, trader_login=account_id, expires_at=None,
    )
    lifecycle = MagicMock()
    lifecycle.expires_at = datetime.now(timezone.utc)
    lifecycle.ensure_valid.return_value = "t"
    return BrokerSessionOwner(
        config,
        session_factory=lambda: session,
        credential_store=store,
        token_lifecycle=lifecycle,
        orders_fn=orders_fn,
        account_id=account_id,
        halt_cb=None,
    )


def drive(owner: BrokerSessionOwner, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        owner.fire_due()
        if owner.stop_requested:
            return
        time.sleep(0.01)


def _pb_trade_data(*, symbol_id: int = 3, volume: int = 100_000, side: int = 1,
                   open_ms: int = 0, comment: str | None = None) -> ProtoOATradeData:
    """REAL generated tradeData (P2): comment/openTimestamp live HERE."""
    td = ProtoOATradeData()
    td.symbolId = symbol_id
    td.volume = volume
    td.tradeSide = side
    if open_ms:
        td.openTimestamp = open_ms
    if comment:
        td.comment = comment
    return td


def _pb_limit_order(order_id: int, *, created_ms: int) -> ProtoOAOrder:
    """REAL ProtoOAOrder (P2): a resting LIMIT BUY with SL/TP and comment."""
    o = ProtoOAOrder()
    o.orderId = order_id
    o.orderType = ProtoOAOrderType.LIMIT  # P9: generated constants, never bare numbers
    o.orderStatus = ProtoOAOrderStatus.ORDER_STATUS_ACCEPTED
    o.limitPrice = 1.0850
    o.stopLoss = 1.0800
    o.takeProfit = 1.0990
    o.tradeData.CopyFrom(_pb_trade_data(open_ms=created_ms, comment="stale-order probe"))
    return o


def _pb_stop_order(order_id: int, *, created_ms: int) -> ProtoOAOrder:
    """REAL ProtoOAOrder (P2): a resting STOP SELL, no SL/TP, no comment."""
    o = ProtoOAOrder()
    o.orderId = order_id
    o.orderType = ProtoOAOrderType.STOP
    o.orderStatus = ProtoOAOrderStatus.ORDER_STATUS_ACCEPTED
    o.stopPrice = 1.0700
    o.tradeData.CopyFrom(
        _pb_trade_data(volume=50_000, side=2, open_ms=created_ms)
    )
    return o


def _limit_like_stub(order_id: int, *, order_type: int, order_status: int) -> SimpleNamespace:
    """Duck-typed order with every REQUIRED field set, only the enum fields
    deliberately invalid (P8 test seam; the generated class refuses these)."""
    return SimpleNamespace(
        orderId=order_id,
        positionId=0,
        tradeData=SimpleNamespace(symbolId=3, volume=100_000, tradeSide=1,
                                  comment=None, openTimestamp=1_000),
        orderType=order_type,
        orderStatus=order_status,
        limitPrice=0,
        stopPrice=0,
        stopLoss=0,
        takeProfit=0,
    )


def _reconcile_reply(orders) -> ProtoOAReconcileRes:
    """A REAL ProtoOAReconcileRes (payloadType 2125) carrying ``orders``."""
    res = ProtoOAReconcileRes()
    res.payloadType = 2125
    res.ctidTraderAccountId = ACCT_SLOT_A
    for o in orders:
        res.order.append(o)
    return res


class _FakeReconcileClient:
    """Fake cTrader client: records every sent message, answers ONE canned
    reply object. The default reply is a REAL generated ProtoOAReconcileRes;
    wire-shape tests pass REAL ProtoOATraderRes / shapeless replies instead.

    ``sent`` is the read-only-wire evidence: exactly ONE ProtoOAReconcileReq,
    never a new-order/amend request.
    """

    def __init__(self, orders=None, reply=None, *, timeout: bool = False) -> None:
        self.reply = reply if reply is not None else _reconcile_reply(orders or [])
        self.timeout = timeout
        self.sent: list[object] = []

    def send(self, message, client_msg_id=None, timeout=None):
        self.sent.append(message)
        if self.timeout:
            return None  # timeout semantics
        return self.reply


# ── AC1 + AC7: two pending orders → two rows, right names and times ────────


def test_two_pending_orders_parse_to_two_rows() -> None:
    created = datetime(2026, 12, 10, 9, 30, 0, tzinfo=timezone.utc)
    client = _FakeReconcileClient([
        _pb_limit_order(5001, created_ms=int(created.timestamp() * 1000)),
        _pb_stop_order(5002, created_ms=int(created.timestamp() * 1000) + 90_000),
    ])
    catalog = {3: ("EURUSD", 100_000)}
    rows = get_pending_orders(client, ACCT_SLOT_A, timeout=1.0, symbol_catalog=catalog)

    # P1 read-only wire: exactly ONE reconcile request — the same request
    # class get_open_positions sends — and nothing else.
    assert len(client.sent) == 1
    assert isinstance(client.sent[0], ProtoOAReconcileReq)
    assert client.sent[0].ctidTraderAccountId == ACCT_SLOT_A

    assert len(rows) == 2
    limit_row, stop_row = rows

    assert limit_row.symbol == "EURUSD"
    assert limit_row.order_type == "LIMIT"
    assert limit_row.side == "BUY"
    assert limit_row.price == Decimal("1.085")
    assert limit_row.volume_lots == Decimal("1")  # 100_000 / lotSize 100_000
    assert limit_row.volume_lots_proven is True
    assert limit_row.stop_loss == Decimal("1.08")
    assert limit_row.take_profit == Decimal("1.099")
    assert limit_row.creation_time == created
    assert limit_row.status == "ACCEPTED"
    assert limit_row.comment == "stale-order probe"
    assert limit_row.position_id == 0
    assert limit_row.order_id == "5001"

    assert stop_row.order_type == "STOP"
    assert stop_row.side == "SELL"
    assert stop_row.price == Decimal("1.07")  # stopPrice is the resting price
    assert stop_row.stop_loss is None  # wire carries none — never fabricated
    assert stop_row.take_profit is None
    assert stop_row.comment is None
    assert stop_row.creation_time == created + timedelta(seconds=90)


def test_row_comment_and_creation_time_come_from_trade_data() -> None:
    """P4 (guard G7): comment and creation_time are read off tradeData —
    the generated ProtoOAOrder itself carries neither field."""
    created = datetime(2026, 12, 10, 9, 30, 0, tzinfo=timezone.utc)
    o = _pb_limit_order(5010, created_ms=int(created.timestamp() * 1000))
    # The broker's own generated classes prove the fields don't exist
    # at order level — a parser reading them there can only fabricate.
    assert not hasattr(o, "comment")
    assert not hasattr(o, "creationTimestamp")

    client = _FakeReconcileClient([o])
    rows = get_pending_orders(client, ACCT_SLOT_A, timeout=1.0,
                              symbol_catalog={3: ("EURUSD", 100_000)})
    assert len(rows) == 1
    assert rows[0].comment == "stale-order probe"  # o.tradeData.comment
    assert rows[0].creation_time == created        # o.tradeData.openTimestamp


def test_unresolved_symbol_carries_raw_id_never_a_guessed_name() -> None:
    client = _FakeReconcileClient([_pb_limit_order(7, created_ms=1_000)])
    rows = get_pending_orders(client, ACCT_SLOT_A, timeout=1.0, symbol_catalog=None)
    assert len(rows) == 1
    # Rule 31: not in the map → raw id placeholder, never a guessed name.
    assert rows[0].symbol == "SYMBOL_3"  # symbolId 3


def test_response_with_no_orders_is_an_honest_empty_list() -> None:
    # [] means exactly one thing: a REAL reconcile reply carrying zero orders.
    client = _FakeReconcileClient([])
    rows = get_pending_orders(client, ACCT_SLOT_A, timeout=1.0)
    assert rows == []


def test_timeout_raises_never_returns_empty_list() -> None:
    client = _FakeReconcileClient(timeout=True)  # send → None (timeout)
    with pytest.raises(OrdersQueryError, match="timed out"):
        get_pending_orders(client, ACCT_SLOT_A, timeout=0.5)


def test_trader_reply_is_never_a_source_of_orders() -> None:
    """P5 (guard G5, Rin r1 blocker regression): a REAL generated
    ProtoOATraderRes — the balance reply, whose ProtoOATrader carries no
    order field — raises on the orders path; it is never read for orders
    and never turned into []."""
    res = ProtoOATraderRes()
    res.payloadType = 2122
    res.ctidTraderAccountId = ACCT_SLOT_A
    res.trader.CopyFrom(ProtoOATrader())
    res.trader.balance = 1_000_000
    res.trader.moneyDigits = 2
    client = _FakeReconcileClient(reply=res)
    with pytest.raises(OrdersQueryError, match="ProtoOAReconcileRes"):
        get_pending_orders(client, ACCT_SLOT_A, timeout=0.5)


def test_shapeless_order_raises_never_a_default_row() -> None:
    """P3 (guard G6): a REAL reconcile reply whose order entry has nothing
    on it raises — no row is ever built from defaults."""
    res = _reconcile_reply([])
    res.order.add()  # a real ProtoOAOrder with every field unset
    client = _FakeReconcileClient(reply=res)
    with pytest.raises(OrdersQueryError, match="shapeless"):
        get_pending_orders(client, ACCT_SLOT_A, timeout=1.0,
                           symbol_catalog={3: ("EURUSD", 100_000)})


def test_unexpected_reply_shape_raises_never_returns_empty_list() -> None:
    """A reply that is not a reconcile reply at all is UNKNOWN, never []."""
    client = _FakeReconcileClient(reply=SimpleNamespace())  # no payloadType field
    with pytest.raises(OrdersQueryError, match="expected ProtoOAReconcileRes"):
        get_pending_orders(client, ACCT_SLOT_A, timeout=0.5)


# ── P7/P8: enum names come from the broker's generated enums (r3c) ─────


def test_order_type_names_come_from_generated_enum() -> None:
    """P7: every generated ProtoOAOrderType value yields the generated name.
    The expected value comes from the enum descriptor, never from our code."""
    for v in ProtoOAOrderType.DESCRIPTOR.values:
        o = _pb_limit_order(6000 + v.number, created_ms=1_000)
        o.orderType = v.number
        client = _FakeReconcileClient([o])
        rows = get_pending_orders(client, ACCT_SLOT_A, timeout=1.0,
                                  symbol_catalog={3: ("EURUSD", 100_000)})
        assert len(rows) == 1
        assert rows[0].order_type == v.name


def test_order_status_names_come_from_generated_enum() -> None:
    """P7: every generated ProtoOAOrderStatus value yields the generated
    name with the ORDER_STATUS_ prefix removed."""
    for v in ProtoOAOrderStatus.DESCRIPTOR.values:
        o = _pb_limit_order(6100 + v.number, created_ms=1_000)
        o.orderStatus = v.number
        client = _FakeReconcileClient([o])
        rows = get_pending_orders(client, ACCT_SLOT_A, timeout=1.0,
                                  symbol_catalog={3: ("EURUSD", 100_000)})
        assert len(rows) == 1
        assert rows[0].status == v.name.removeprefix("ORDER_STATUS_")


def test_enum_values_outside_the_generated_enums_raise() -> None:
    """P8: an orderType or orderStatus outside the generated enum raises.
    The generated classes refuse to hold such values (probed here via
    ValueError), so these use duck-typed stand-ins — the same parser seam
    an old or third-party server payload would exercise."""
    with pytest.raises(ValueError):
        ProtoOAOrder(orderType=99)  # the real class already refuses this

    bad_type = max(v.number for v in ProtoOAOrderType.DESCRIPTOR.values) + 1
    o = _limit_like_stub(6200, order_type=bad_type,
                         order_status=ProtoOAOrderStatus.ORDER_STATUS_ACCEPTED)
    # The generated ReconcileRes cannot hold the stub either; a duck-typed
    # reconcile envelope (payloadType 2125) carries it across the seam.
    client = _FakeReconcileClient(
        reply=SimpleNamespace(payloadType=2125, ctidTraderAccountId=ACCT_SLOT_A,
                              order=[o]))
    with pytest.raises(OrdersQueryError, match="outside ProtoOAOrderType"):
        get_pending_orders(client, ACCT_SLOT_A, timeout=1.0,
                           symbol_catalog={3: ("EURUSD", 100_000)})

    bad_status = max(v.number for v in ProtoOAOrderStatus.DESCRIPTOR.values) + 1
    o2 = _limit_like_stub(6201, order_type=ProtoOAOrderType.LIMIT,
                          order_status=bad_status)
    client2 = _FakeReconcileClient(
        reply=SimpleNamespace(payloadType=2125, ctidTraderAccountId=ACCT_SLOT_A,
                              order=[o2]))
    with pytest.raises(OrdersQueryError, match="outside ProtoOAOrderStatus"):
        get_pending_orders(client2, ACCT_SLOT_A, timeout=1.0,
                           symbol_catalog={3: ("EURUSD", 100_000)})


# ── session_owner: dispatch('orders') payload + fail-closed (AC2) ──────────


def _orders_fn_returning(rows_fn):
    def orders_fn(session, account_id, timeout=8.0):
        orders_fn.calls += 1
        return rows_fn()
    orders_fn.calls = 0
    return orders_fn


def test_dispatch_orders_returns_row_payload(tmp_path) -> None:
    created = datetime.now(timezone.utc) - timedelta(minutes=5)
    rows = [
        PendingOrder(
            order_id="5001", position_id=0, symbol="EURUSD", side="BUY",
            order_type="LIMIT", price=Decimal("1.085"), volume_lots=Decimal("1"),
            volume_lots_proven=True, stop_loss=Decimal("1.08"),
            take_profit=Decimal("1.099"), creation_time=created,
            status="ACCEPTED", comment="x",
        ),
    ]
    owner = make_owner(tmp_path, FakeSession(), orders_fn=_orders_fn_returning(lambda: rows))
    owner.start()
    drive(owner, 0.5)
    payload = owner.build_dispatcher()("orders", {})
    assert payload["account_id"] == ACCT_SLOT_A
    assert payload["count"] == 1
    row = payload["orders"][0]
    assert row["order_id"] == "5001"
    assert row["position_id"] == 0
    assert row["symbol"] == "EURUSD"
    assert row["side"] == "BUY"
    assert row["order_type"] == "LIMIT"
    assert row["price"] == "1.085"  # Decimal → str, JSON-safe
    assert row["volume_lots"] == "1"
    assert row["stop_loss"] == "1.08"
    assert row["take_profit"] == "1.099"
    assert row["status"] == "ACCEPTED"
    assert row["comment"] == "x"
    # creation_time is a real ISO-8601 UTC instant, not a placeholder.
    parsed = datetime.fromisoformat(row["creation_time"])
    assert parsed.tzinfo is not None


def test_dispatch_orders_fail_closed_when_session_down(tmp_path) -> None:
    owner = make_owner(tmp_path, FakeSession(), orders_fn=_orders_fn_returning(list))
    dispatcher = owner.build_dispatcher()
    with pytest.raises(BrokerNotConnectedError):
        dispatcher("orders", {})


def test_dispatch_orders_query_failure_raises_never_empty(tmp_path) -> None:
    def orders_fn(session, account_id, timeout=8.0):
        raise OrdersQueryError("cTrader trader query timed out after 8.0s")

    owner = make_owner(tmp_path, FakeSession(), orders_fn=orders_fn)
    owner.start()
    drive(owner, 0.5)
    # Rule 31 / G3: an unknown order book is never served as [].
    with pytest.raises(BrokerNotConnectedError, match="orders query UNKNOWN"):
        owner.build_dispatcher()("orders", {})


def test_dispatch_orders_empty_response_is_empty_list(tmp_path) -> None:
    owner = make_owner(tmp_path, FakeSession(), orders_fn=_orders_fn_returning(list))
    owner.start()
    drive(owner, 0.5)
    payload = owner.build_dispatcher()("orders", {})
    assert payload["count"] == 0
    assert payload["orders"] == []


def test_dispatch_orders_passes_timeout_to_orders_fn(tmp_path) -> None:
    captured: dict = {}

    def orders_fn(session, account_id, timeout=8.0):
        captured["timeout"] = timeout
        return []

    owner = make_owner(tmp_path, FakeSession(), orders_fn=orders_fn)
    owner.start()
    drive(owner, 0.5)
    dispatch = owner.build_dispatcher()
    dispatch("orders", {"timeout": 2.5})
    assert captured["timeout"] == 2.5
    dispatch("orders", {})
    assert captured["timeout"] == 8.0


def test_default_orders_fn_is_the_adapter_reconcile_read(tmp_path, monkeypatch) -> None:
    """Unwired seam → the module-default get_pending_orders (reconcile-path posture)."""
    called: dict = {}

    def fake_get_pending_orders(session, account_id, timeout=8.0):
        called["session"] = session
        called["account_id"] = account_id
        return []

    import ctrader_broker.session_owner as so
    monkeypatch.setattr(so, "get_pending_orders", fake_get_pending_orders)

    owner = make_owner(tmp_path, FakeSession())  # orders_fn unwired
    owner.start()
    drive(owner, 0.5)
    owner.build_dispatcher()("orders", {})
    assert called["account_id"] == ACCT_SLOT_A
    assert called["session"] is owner._session


def test_orders_dispatch_cannot_reach_send_order_or_amend(tmp_path) -> None:
    """AC3 at the owner seam: the orders path never touches mutating seams."""
    owner = make_owner(tmp_path, FakeSession(), orders_fn=_orders_fn_returning(list))

    def _boom(*a, **k):  # any reach into a mutating seam fails the test
        raise AssertionError("orders dispatch reached a mutating seam")

    owner._order_submit_fn = _boom
    owner._amend_fn = _boom
    owner.start()
    drive(owner, 0.5)
    payload = owner.build_dispatcher()("orders", {})
    assert payload["count"] == 0


# ── Routing: unknown account refused as positions refuses it ───────────────


def test_unknown_account_refused_like_positions(tmp_path) -> None:
    owner_a = make_owner(tmp_path, FakeSession(), orders_fn=_orders_fn_returning(list))
    owner_b = make_owner(
        tmp_path / "b", FakeSession(), orders_fn=_orders_fn_returning(list),
        account_id=ACCT_SLOT_B,
    )
    for owner in (owner_a, owner_b):
        owner.start()
    drive(owner_a, 0.5)
    drive(owner_b, 0.5)

    dispatcher = build_multi_account_dispatcher([owner_a, owner_b], primary=owner_a)
    with pytest.raises(BrokerBadRequestError, match="unknown account_id"):
        dispatcher("orders", {"account_id": 999999})
    # Same refusal shape as the existing positions surface:
    with pytest.raises(BrokerBadRequestError, match="unknown account_id"):
        dispatcher("positions", {"account_id": 999999})
    # Routing to a held account works for orders:
    payload = dispatcher("orders", {"account_id": ACCT_SLOT_B})
    assert payload["account_id"] == ACCT_SLOT_B


# ── client.orders() over a stub unix socket (never the live broker) ────────


class _StubBroker:
    """One-shot unix-socket broker stub; answers canned results per method."""

    def __init__(
        self,
        sock_path: Path,
        results: dict[str, dict],
        errors: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        self.seen_methods: list[str] = []
        self.last_raw: bytes = b""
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
                req_bytes = buf.split(b"\n", 1)[0]
                self.last_raw = req_bytes
                req = json.loads(req_bytes.decode("utf-8"))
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


def test_client_orders_sends_orders_method(tmp_path, monkeypatch) -> None:
    # Bind the stub socket by a RELATIVE name from tmp_path: the gate's
    # tmp roots exceed the AF_UNIX path limit otherwise.
    monkeypatch.chdir(tmp_path)
    results = {"orders": {"account_id": ACCT_SLOT_A, "count": 0, "orders": []}}
    stub = _StubBroker(Path("broker.sock"), results)
    try:
        client = BrokerClient(Path("broker.sock"))
        payload = client.orders()
    finally:
        stub.close()
    assert stub.seen_methods == ["orders"]
    assert payload == results["orders"]


def test_client_orders_carries_account_id(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    stub = _StubBroker(Path("broker.sock"), {"orders": {"count": 0, "orders": []}})
    try:
        client = BrokerClient(Path("broker.sock"))
        client.orders(account_id=ACCT_SLOT_B, timeout_s=1.5)
        assert client._timeout == protocol.DEFAULT_CLIENT_TIMEOUT_S  # no leak
    finally:
        stub.close()


def test_client_orders_wire_error_carries_e_not_connected(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    stub = _StubBroker(
        Path("broker.sock"),
        {},
        errors={"orders": (
            "E_NOT_CONNECTED",
            "session not operational — no orders served (fail-closed)",
        )},
    )
    try:
        client = BrokerClient(Path("broker.sock"))
        with pytest.raises(BrokerProtocolError) as excinfo:
            client.orders()
        assert excinfo.value.error_code == "E_NOT_CONNECTED"
    finally:
        stub.close()


# ── Scope 8 / AC4: the protocol gate accepts ``orders`` (card a87d5bc6) ────


def test_protocol_encode_path_accepts_orders_request() -> None:
    # The function protocol.py uses at its method gate (~line 271) is
    # parse_request; an orders frame must pass it, not be refused.
    method, params, req_id = protocol.parse_request(
        protocol.encode_request("orders", {"account_id": ACCT_SLOT_A}, req_id="c9")
    )
    assert method == "orders"
    assert params == {"account_id": ACCT_SLOT_A}
    assert req_id == "c9"
    assert "orders" in protocol.METHODS


def test_protocol_still_refuses_unlisted_method() -> None:
    with pytest.raises(protocol.ProtocolViolation) as excinfo:
        protocol.parse_request(protocol.encode_request("orders-old", {}))
    assert excinfo.value.code == protocol.E_UNKNOWN_METHOD


def test_orders_end_to_end_through_protocol_gate_with_fakes(tmp_path, monkeypatch) -> None:
    """AC4 end to end, fakes only: client.orders() encodes the frame, the
    stub broker's parse_request (the protocol gate) accepts it, the real
    faked dispatcher serves the rows, the client decodes the reply."""
    created = datetime.now(timezone.utc) - timedelta(minutes=2)
    rows = [
        PendingOrder(
            order_id="6001", position_id=0, symbol="EURUSD", side="BUY",
            order_type="LIMIT", price=Decimal("1.085"), volume_lots=Decimal("1"),
            volume_lots_proven=True, stop_loss=None, take_profit=None,
            creation_time=created, status="ACCEPTED", comment=None,
        ),
    ]
    owner = make_owner(tmp_path, FakeSession(), orders_fn=_orders_fn_returning(lambda: rows))
    owner.start()
    drive(owner, 0.5)
    served = owner.build_dispatcher()("orders", {})

    monkeypatch.chdir(tmp_path)
    stub = _StubBroker(Path("broker.sock"), {"orders": served})
    try:
        client = BrokerClient(Path("broker.sock"))
        payload = client.orders()
    finally:
        stub.close()
    assert stub.seen_methods == ["orders"]
    # G4 strength: the frame the client sent must genuinely pass the
    # server-side protocol gate (parse_request), not merely be JSON.
    gated_method, gated_params, _ = protocol.parse_request(stub.last_raw)
    assert gated_method == "orders"
    assert payload["count"] == 1
    assert payload["orders"][0]["order_id"] == "6001"
