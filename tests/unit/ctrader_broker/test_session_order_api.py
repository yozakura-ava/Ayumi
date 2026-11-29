"""Card b761beaf A4 — SessionOrderApi unit tests (fake session, no transport).

Covers: market/limit ProtoOANewOrderReq construction (orderType ints,
per-symbol lots→wire volume — card 0b27abc1 r3: wire = lots × lotSize,
10^5 FX majors / 100 XAUUSD; the universal ×10^7 ruling is REVERSED,
prices are ABSOLUTE DOUBLES on the order surface — card 0c3fb6b0 r2:
this SDK generation's NewOrderReq.stopLoss/takeProfit/limitPrice are
proto double (descriptor-verified; the old ×10**5 int64 scaling sent
SL=108350.0 and the server refused every order with TRADING_BAD_STOPS)),
execution-event correlation (clientOrderId echo →
filled verdict + on_order_filled callback), order-error correlation
(→ rejected + on_order_rejected), and the indeterminate no-event
verdict.

RULE #1: these tests ride a FAKE session only — no cTrader connection,
no credentials.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from adapters.ctrader.broker_order_state import SessionOrderApi
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAClosePositionReq,
    ProtoOANewOrderReq,
    ProtoOAReconcileReq,
    ProtoOASymbolByIdReq,
    ProtoOASymbolsListReq,
)

_ACCOUNT_ID = 12345


class FakeSymbolsPayload:
    def __init__(self, pairs: dict[str, int],
                 lots: dict[str, int] | None = None) -> None:
        # Card 0c3fb6b0: model the REAL demo-server light list — entries
        # carry NO usable lotSize (the vendored SDK's SymbolsListReq has
        # no includeSymbols field); full details arrive only via
        # ProtoOASymbolByIdReq (FakeSession answers that below).
        self.symbol = [
            SimpleNamespace(symbolName=name, symbolId=sid,
                            lotSize=(lots or {}).get(name, 0),
                            digits=3 if name.endswith("JPY") else 5)
            for name, sid in pairs.items()
        ]


class FakeSession:
    """Duck-typed cTraderSession: captures handlers + sent requests.

    ``send`` answers SymbolsListReq from ``symbol_pairs`` and ReconcileReq
    from ``positions`` (position_id → (symbolId, wire volume)); NewOrderReq
    / ClosePositionReq get NO sync ack (returns None) — the execution
    event drives the verdict, exactly the production semantics the API
    must handle.
    """

    def __init__(self, symbol_pairs: dict[str, int],
                 positions: dict[int, tuple[int, int]] | None = None,
                 *, detail_lots: dict[int, int] | None = None) -> None:
        self.symbol_pairs = symbol_pairs
        # r3: reconcile store — position_id → (symbolId, wire volume).
        self.positions = positions if positions is not None else {
            777: (3, 1_000),   # EURUSD 0.01 lots
            888: (3, 1_000),   # EURUSD 0.01 lots
        }
        # Card 0c3fb6b0: SymbolById detail answers (symbolId → lotSize);
        # default 100_000 FX unless a test forces an unprovable symbol.
        self.detail_lots = detail_lots or {}
        self.handlers: dict[int, list] = {}
        self.sent: list[tuple[object, str]] = []

    def register_message_handler(self, payload_type, handler) -> None:
        self.handlers.setdefault(payload_type, []).append(handler)

    def send(self, req, client_msg_id, timeout=30):
        self.sent.append((req, client_msg_id))
        if isinstance(req, ProtoOASymbolsListReq):
            return SimpleNamespace(_fake="res")
        if isinstance(req, ProtoOASymbolByIdReq):
            wanted = set(int(i) for i in req.symbolId)
            return SimpleNamespace(
                _fake="by_id",
                symbol=[
                    SimpleNamespace(symbolId=sid,
                                    lotSize=self.detail_lots.get(sid, 100_000),
                                    symbolName=name,
                                    digits=3 if name.endswith("JPY") else 5)
                    for name, sid in self.symbol_pairs.items()
                    if sid in wanted
                ],
            )
        if isinstance(req, ProtoOAReconcileReq):
            return SimpleNamespace(position=[
                SimpleNamespace(
                    positionId=pid,
                    tradeData=SimpleNamespace(symbolId=sid, volume=vol),
                )
                for pid, (sid, vol) in self.positions.items()
            ])
        return None  # NewOrderReq/ClosePositionReq: await execution event


@pytest.fixture()
def session() -> FakeSession:
    return FakeSession({"EURUSD": 3, "USDJPY": 5})


@pytest.fixture()
def api(session: FakeSession, monkeypatch) -> SessionOrderApi:
    import adapters.ctrader.broker_order_state as boa

    def fake_extract(message):
        if getattr(message, "_fake", None) == "res":
            return FakeSymbolsPayload(session.symbol_pairs)
        return message  # identity for raw payloads

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(fake_extract))
    api = SessionOrderApi(session, _ACCOUNT_ID)
    # Seam (card b761beaf): seed the symbol cache to skip the round-trip
    # except where the resolution itself is under test. r3: the lot-size
    # cache is seeded alongside (per-symbol wire authority, keyed by name
    # AND symbolId).
    api._symbol_ids = {"EURUSD": 3, "USDJPY": 5}
    api._symbol_lots = {
        "EURUSD": 100_000, "USDJPY": 100_000,
        3: 100_000, 5: 100_000,
    }
    api._symbol_digits = {"EURUSD": 5, "USDJPY": 3}
    return api


def _new_order_req(session: FakeSession) -> ProtoOANewOrderReq:
    reqs = [r for r, _ in session.sent if isinstance(r, ProtoOANewOrderReq)]
    assert reqs, "no ProtoOANewOrderReq was sent"
    return reqs[-1]


def _exec_payload(coid: str, exec_type: int, *, position_id: int = 555,
                  raw_price: float = 1.08551) -> SimpleNamespace:
    return SimpleNamespace(
        order=SimpleNamespace(clientOrderId=coid, orderId=900001,
                              positionId=position_id),
        position=SimpleNamespace(positionId=position_id, price=raw_price),
        deal=SimpleNamespace(executionPrice=0),
        executionType=exec_type,
        errorCode="",
        description="",
    )


# ── Request construction ────────────────────────────────────────────────────


def test_market_order_req_construction(api: SessionOrderApi, session: FakeSession) -> None:
    result = api.send_order("EURUSD", "buy", "market", 0.01,
                            sl=1.08, tp=1.09, timeout=0.1)
    req = _new_order_req(session)
    assert req.ctidTraderAccountId == _ACCOUNT_ID
    assert req.symbolId == 3
    assert req.orderType == 1  # MARKET (plain-int enum)
    assert req.tradeSide == 1  # BUY
    assert req.volume == 1_000  # 0.01 lots × 100_000 (per-symbol lotSize, r3)
    assert req.stopLoss == 1.08   # absolute DOUBLE (0c3fb6b0 r2)
    assert req.takeProfit == 1.09
    assert req.clientOrderId.startswith("bk-")
    # No execution event within 0.1s → indeterminate submitted verdict.
    assert result["status"] == "submitted"
    assert result["accepted"] is True
    assert result["reason"] == "indeterminate_no_execution_event"
    assert result["order_id"].startswith("bk-")


def test_limit_order_req_construction(api: SessionOrderApi, session: FakeSession) -> None:
    api.send_order("EURUSD", "sell", "limit", 0.02, price=155.25,
                   sl=155.8, tp=154.2, timeout=0.1)
    req = _new_order_req(session)
    assert req.orderType == 2  # LIMIT
    assert req.tradeSide == 2  # SELL
    assert req.limitPrice == 155.25  # absolute DOUBLE (0c3fb6b0 r2)
    assert req.volume == 2_000  # 0.02 lots × 100_000 (per-symbol lotSize, r3)


def test_symbol_resolution_round_trip(session: FakeSession, monkeypatch) -> None:
    """No cache seeded → SymbolsListReq resolves EURUSD → 3."""
    import adapters.ctrader.broker_order_state as boa

    def fake_extract(message):
        if getattr(message, "_fake", None) == "res":
            return FakeSymbolsPayload(session.symbol_pairs)
        return message

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(fake_extract))
    api = SessionOrderApi(session, _ACCOUNT_ID)
    result = api.send_order("EURUSD", "buy", "market", 0.01,
                            sl=1.08, tp=1.09, timeout=0.1)
    assert result["status"] == "submitted"
    symbols_reqs = [r for r, _ in session.sent if isinstance(r, ProtoOASymbolsListReq)]
    assert len(symbols_reqs) == 1
    assert api._symbol_ids["EURUSD"] == 3
    # r3: the round-trip caches the per-symbol lot size too. Card
    # 0c3fb6b0: the light list carries lotSize=0 (no includeSymbols in
    # this SDK) so the catalog self-heals via ONE ProtoOASymbolByIdReq
    # detail round-trip and caches what it proves.
    assert api._symbol_lots["EURUSD"] == 100_000
    assert api._symbol_lots[3] == 100_000
    by_id_reqs = [r for r, _ in session.sent
                  if isinstance(r, ProtoOASymbolByIdReq)]
    assert len(by_id_reqs) == 1, "ONE SymbolById detail round-trip on cold cache"
    assert sorted(by_id_reqs[0].symbolId) == [3, 5]
    # r3: the request asks for full symbol details when the runtime proto
    # carries the field (the installed SDK's ProtoOASymbolsListReq has NO
    # includeSymbols field — descriptor-verified; see broker_order_state).
    if "includeSymbols" in ProtoOASymbolsListReq.DESCRIPTOR.fields_by_name:
        assert symbols_reqs[-1].includeSymbols is True
    # Second order rides the cache (no second SymbolsListReq).
    api.send_order("EURUSD", "buy", "market", 0.01, sl=1.08, tp=1.09, timeout=0.1)
    assert len([r for r, _ in session.sent
                if isinstance(r, ProtoOASymbolsListReq)]) == 1
    assert len([r for r, _ in session.sent
                if isinstance(r, ProtoOASymbolByIdReq)]) == 1


def test_light_symbol_list_details_fix_wire_volume(
        session: FakeSession, monkeypatch) -> None:
    """Card 0c3fb6b0 regression: demo SymbolsListRes is the LIGHT list
    (lotSize=0 everywhere); the SymbolById detail round-trip must fill
    _symbol_lots so the r3 lot gate PASSES and the wire volume is
    lots × lotSize — before the fix every order died
    "wire lot size unresolved" and the live path was down."""
    import adapters.ctrader.broker_order_state as boa

    def fake_extract(message):
        if getattr(message, "_fake", None) == "res":
            return FakeSymbolsPayload(session.symbol_pairs)
        return message  # "by_id" res is already a ready-made payload

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(fake_extract))
    api = SessionOrderApi(session, _ACCOUNT_ID)
    assert api._symbol_lots == {}  # cold: nothing cached yet
    result = api.send_order("USDJPY", "sell", "market", 0.02,
                            sl=158.9, tp=158.6, timeout=0.1)
    assert result["status"] == "submitted"
    req = _new_order_req(session)
    assert req.symbolId == 5
    assert req.volume == 2_000  # 0.02 lots × 100_000 via SymbolById details
    assert api._symbol_lots["USDJPY"] == 100_000
    assert api._symbol_lots[5] == 100_000


def test_unknown_symbol_fails_loud(api: SessionOrderApi) -> None:
    with pytest.raises(KeyError):
        api.send_order("GBPUSD", "buy", "market", 0.01, sl=1.0, tp=1.1)


def test_naked_order_forbidden_is_bad_request_class(
    api: SessionOrderApi, session: FakeSession,
) -> None:
    """rin-r1 LOW-3: the naked-order refusal is a REQUEST-SHAPE error —
    it must surface as BrokerBadRequestError (wire E_BAD_REQUEST via
    ``.code``), not a bare ValueError that IPC envelopes as E_INTERNAL.
    """
    from ctrader_broker.errors import BrokerBadRequestError

    with pytest.raises(BrokerBadRequestError, match="naked"):
        api.send_order("EURUSD", "buy", "market", 0.01)
    assert not [r for r, _ in session.sent
                if isinstance(r, ProtoOANewOrderReq)]
    # Wire class contract: ipc.py maps BrokerError.code → error envelope.
    try:
        api.send_order("EURUSD", "sell", "limit", 0.01, price=1.0)
    except BrokerBadRequestError as exc:
        assert exc.code == "E_BAD_REQUEST"


def test_handler_registration_captured(session: FakeSession, monkeypatch) -> None:
    import adapters.ctrader.broker_order_state as boa
    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(lambda m: m))
    SessionOrderApi(session, _ACCOUNT_ID)
    assert 2126 in session.handlers, "execution-event handler not registered"
    assert 2132 in session.handlers, "order-error handler not registered"


# ── Execution-event correlation ─────────────────────────────────────────────


def test_execution_filled_resolves_and_fires_callback(
    api: SessionOrderApi, session: FakeSession, monkeypatch,
) -> None:
    import adapters.ctrader.broker_order_state as boa
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
    )

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(lambda m: m))
    fired: list = []
    api.register_order_callback(
        "on_order_filled", lambda order_ns, payload: fired.append((order_ns, payload))
    )
    payload = _exec_payload("placeholder", ProtoOAExecutionType.Value("ORDER_FILLED"))

    result_holder: dict = {}

    def run() -> None:
        result_holder["res"] = api.send_order(
            "EURUSD", "buy", "market", 0.01, sl=1.08, tp=1.09, timeout=5.0,
        )

    t = threading.Thread(target=run)
    t.start()
    deadline = time.time() + 2
    while time.time() < deadline and not api._pending:
        time.sleep(0.005)
    # Grab the REAL clientOrderId the API generated for this order.
    real_coid = next(iter(api._pending))
    payload.order.clientOrderId = real_coid
    handler = session.handlers[2126][-1]
    handler(payload)
    t.join(5)
    assert not t.is_alive(), "send_order never resolved"
    result = result_holder["res"]
    assert result["status"] == "filled"
    assert result["accepted"] is True
    assert result["position_id"] == 555
    assert result["filled_price"] == pytest.approx(1.08551)
    assert result["reason"] == ""
    assert fired, "on_order_filled callback never fired"
    order_ns, cb_payload = fired[0]
    assert order_ns.order_id == real_coid
    assert order_ns.position_id == 555
    assert order_ns.filled_price == pytest.approx(1.08551)
    assert cb_payload is payload


def test_clientless_execution_fill_preserves_client_order_route(
    api: SessionOrderApi, session: FakeSession, monkeypatch,
) -> None:
    """A clientless fill must fan out using the generated clientOrderId.

    cTrader can send ORDER_FILLED with only the numeric orderId. The
    broker correlates that event to the pending entry, then the callback
    must retain the bk-* route key used by FeedHub rather than exposing
    the numeric wire orderId to the submitting client path.
    """
    import json

    import adapters.ctrader.broker_order_state as boa
    from ctrader_broker.feed_hub import FeedHub
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
    )

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(lambda m: m))
    frames: list[tuple[bytes, list[int]]] = []
    hub = FeedHub(
        broadcast_fn=lambda frame, cids: frames.append((frame, cids)) or len(cids)
    )
    client_id = 117
    hub.subscribe(client_id, ["order"], ["XAUUSD"])
    api.register_order_callback(
        "on_order_filled",
        lambda order_ns, _payload: hub.emit_order_event(
            order_ns.order_id,
            "filled",
            {
                "position_id": order_ns.position_id,
                "filled_price": order_ns.filled_price,
            },
        ),
    )
    result_holder: dict = {}

    def run() -> None:
        result_holder["result"] = api.send_order(
            "EURUSD", "buy", "market", 0.01,
            sl=1.08, tp=1.09, timeout=5.0,
            on_order_id=lambda order_id: hub.route_order(order_id, client_id),
        )

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.time() + 2
    while time.time() < deadline and not api._pending:
        time.sleep(0.005)
    client_order_id = next(iter(api._pending))
    payload = _exec_payload(
        "", ProtoOAExecutionType.Value("ORDER_FILLED"), raw_price=1.08551,
    )
    payload.order.orderId = 330445932
    api._session.handlers[2126][-1](payload)
    thread.join(5)

    assert not thread.is_alive(), "clientless terminal event never resolved"
    assert result_holder["result"]["status"] == "filled"
    assert result_holder["result"]["order_id"] == client_order_id
    assert frames, "filled event was not delivered to the order channel"
    frame = json.loads(frames[0][0].decode())
    assert frames[0][1] == [client_id]
    assert frame["event"] == "order"
    assert frame["data"]["order_id"] == client_order_id


def test_order_error_resolves_rejected_and_fires_callback(
    api: SessionOrderApi, session: FakeSession, monkeypatch,
) -> None:
    import adapters.ctrader.broker_order_state as boa

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(lambda m: m))
    fired: list = []
    api.register_order_callback(
        "on_order_rejected", lambda order_ns, payload: fired.append((order_ns, payload))
    )
    result_holder: dict = {}

    def run() -> None:
        result_holder["res"] = api.send_order(
            "EURUSD", "buy", "limit", 0.01, price=1.0855,
            sl=1.08, tp=1.09, timeout=5.0,
        )

    t = threading.Thread(target=run)
    t.start()
    deadline = time.time() + 2
    while time.time() < deadline and not api._pending:
        time.sleep(0.005)
    error_payload = SimpleNamespace(
        orderId=900002, positionId=0,
        errorCode="TRADING_BAD_STOPS", description="New SL for SELL...",
    )
    handler = session.handlers[2132][-1]
    handler(error_payload)  # sole in-flight → fallback correlation
    t.join(5)
    assert not t.is_alive(), "send_order never resolved"
    result = result_holder["res"]
    assert result["status"] == "rejected"
    assert result["accepted"] is False
    assert "TRADING_BAD_STOPS" in result["reason"]
    assert fired, "on_order_rejected callback never fired"
    order_ns, cb_payload = fired[0]
    assert cb_payload is error_payload


def test_unknown_order_execution_event_ignored(api: SessionOrderApi) -> None:
    """An execution event with a foreign clientOrderId while OTHER orders
    are in flight must NOT resolve anything (no fallback when >1 pending)."""
    # Simulate two in-flight orders.
    from threading import Event
    for i in range(2):
        api._pending[f"bk-{i}"] = {"event": Event(), "result": None,
                                   "accepted": False,
                                   "_client_order_id": f"bk-{i}"}
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
    )
    api._handle_execution_payload(
        _exec_payload("foreign", ProtoOAExecutionType.Value("ORDER_FILLED"))
    )
    for entry in api._pending.values():
        assert entry["result"] is None, "fallback resolved a multi-pending order!"


# ── rin-r1 HIGH-1: TERMINAL-ONLY resolution (sequence regressions) ──────────


def _start_order(api: SessionOrderApi, holder: dict) -> threading.Thread:
    """send_order on a thread (LIMIT lifecycle) + wait for pending reg."""

    def run() -> None:
        holder["res"] = api.send_order(
            "EURUSD", "buy", "limit", 0.01, price=1.0855,
            sl=1.08, tp=1.09, timeout=5.0,
        )

    t = threading.Thread(target=run)
    t.start()
    deadline = time.time() + 2
    while time.time() < deadline and not api._pending:
        time.sleep(0.005)
    assert api._pending, "order never registered pending"
    return t


def _fresh_api(monkeypatch) -> SessionOrderApi:
    import adapters.ctrader.broker_order_state as boa

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(lambda m: m))
    api = SessionOrderApi(FakeSession({"EURUSD": 3}), 12345)
    # Same seam as the module fixture: seed the symbol caches so the
    # sender thread skips the SymbolsList round-trip.
    api._symbol_ids = {"EURUSD": 3}
    api._symbol_lots = {"EURUSD": 100_000, 3: 100_000}
    api._symbol_digits = {"EURUSD": 5}
    return api


def test_accepted_then_filled_fires_on_order_filled_exactly_once(
    monkeypatch,
) -> None:
    """rin-r1 HIGH-1 core regression: LIMIT orders start with
    ORDER_ACCEPTED(2). ACCEPTED must NOT wake the waiter, NOT pop the
    pending entry, NOT fire callbacks; the later ORDER_FILLED(3) fires
    on_order_filled EXACTLY once and send_order returns the FILLED verdict.
    (Pre-r2: send_order returned early at ACCEPTED, the entry was popped,
    and the terminal event was dropped — CALLBACK LOST in rin's probe.)
    """
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
    )

    api = _fresh_api(monkeypatch)
    ACCEPTED = ProtoOAExecutionType.Value("ORDER_ACCEPTED")
    FILLED = ProtoOAExecutionType.Value("ORDER_FILLED")
    fired: list = []
    api.register_order_callback(
        "on_order_filled", lambda ns, p: fired.append((ns, p))
    )

    holder: dict = {}
    t = _start_order(api, holder)
    coid = next(iter(api._pending))
    handler = api._session.handlers[2126][-1]

    handler(_exec_payload(coid, ACCEPTED, position_id=777))
    # Progress event: waiter must STILL be blocked, entry STILL pending.
    time.sleep(0.1)
    assert holder == {}, "ACCEPTED woke the waiter (must be progress-only)"
    entry = api._pending.get(coid)
    assert entry is not None, "ACCEPTED popped the pending entry"
    assert entry["result"] is None, "ACCEPTED set the waiter result"
    assert entry["accepted"] is True, "progress state not recorded"
    assert fired == [], "ACCEPTED fired a terminal callback"

    handler(_exec_payload(coid, FILLED, position_id=777, raw_price=1.08551))
    t.join(5)
    assert not t.is_alive(), "terminal FILLED never resolved the waiter"
    res = holder["res"]
    assert res["status"] == "filled"
    assert res["accepted"] is True
    assert res["position_id"] == 777
    assert res["filled_price"] == pytest.approx(1.08551)
    assert coid not in api._pending, "terminal event must pop the entry"
    assert len(fired) == 1, f"on_order_filled fired {len(fired)} times"
    ns, cb_payload = fired[0]
    assert ns.order_id == coid
    assert ns.status == "filled"  # rin-r1 LOW-2
    assert ns.filled_price == pytest.approx(1.08551)
    assert cb_payload.executionType == FILLED


def test_partial_fills_then_filled_fire_on_order_filled_exactly_once(
    monkeypatch,
) -> None:
    """PARTIAL_FILL(11) → PARTIAL_FILL(11) → ORDER_FILLED(3): both
    partials are PROGRESS (partial volume recorded on the pending entry),
    the terminal FILLED fires on_order_filled EXACTLY once."""
    from types import SimpleNamespace as NS
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
    )

    api = _fresh_api(monkeypatch)
    PARTIAL = ProtoOAExecutionType.Value("ORDER_PARTIAL_FILL")
    FILLED = ProtoOAExecutionType.Value("ORDER_FILLED")
    fired: list = []
    api.register_order_callback(
        "on_order_filled", lambda ns, p: fired.append((ns, p))
    )

    holder: dict = {}
    t = _start_order(api, holder)
    coid = next(iter(api._pending))
    handler = api._session.handlers[2126][-1]

    def partial(volume: int) -> None:
        handler(NS(
            order=NS(clientOrderId=coid, orderId=900001, positionId=0),
            position=NS(positionId=0, price=0),
            deal=NS(executionPrice=0, volume=volume),
            executionType=PARTIAL, errorCode="", description="",
        ))

    partial(40_000)
    time.sleep(0.05)
    partial(30_000)
    time.sleep(0.05)
    assert holder == {}, "PARTIAL_FILL woke the waiter (must be progress-only)"
    entry = api._pending.get(coid)
    assert entry is not None and entry["result"] is None
    assert entry["accepted"] is True
    assert entry["partial_fill"] is True
    assert entry["filled_volume"] == 30_000, "last-known partial volume not kept"
    assert fired == []

    handler(_exec_payload(coid, FILLED, position_id=888, raw_price=1.08551))
    t.join(5)
    assert not t.is_alive()
    assert holder["res"]["status"] == "filled"
    assert len(fired) == 1, f"on_order_filled fired {len(fired)} times"


def test_accepted_then_order_error_fires_on_order_rejected(monkeypatch) -> None:
    """ACCEPTED(2) keeps the entry pending so the later ORDER_ERROR_EVENT
    (payload 2132) resolves it — on_order_rejected fires once with a
    reason built from errorCode + description (rin-r1 LOW-2), and
    send_order returns the rejected verdict."""
    from types import SimpleNamespace as NS
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
    )

    api = _fresh_api(monkeypatch)
    ACCEPTED = ProtoOAExecutionType.Value("ORDER_ACCEPTED")
    fired: list = []
    api.register_order_callback(
        "on_order_rejected", lambda ns, p: fired.append((ns, p))
    )

    holder: dict = {}
    t = _start_order(api, holder)
    coid = next(iter(api._pending))
    exec_handler = api._session.handlers[2126][-1]
    error_handler = api._session.handlers[2132][-1]

    exec_handler(_exec_payload(coid, ACCEPTED, position_id=0))
    time.sleep(0.05)
    assert holder == {} and len(api._pending) == 1

    error_handler(NS(
        orderId=900001, positionId=0,
        errorCode="TRADING_BAD_STOPS", description="New SL for SELL...",
    ))
    t.join(5)
    assert not t.is_alive(), "order error never resolved the waiter"
    res = holder["res"]
    assert res["status"] == "rejected"
    assert res["accepted"] is False
    assert "TRADING_BAD_STOPS" in res["reason"]
    assert api._pending == {}, "terminal error must pop the entry"
    assert len(fired) == 1, f"on_order_rejected fired {len(fired)} times"
    ns, cb_payload = fired[0]
    assert ns.status == "rejected"
    assert ns.reason == "TRADING_BAD_STOPS: New SL for SELL..."
    assert "proto" not in ns.reason.lower()  # never a str(proto) dump


def test_duplicate_terminal_event_fires_callback_exactly_once(monkeypatch) -> None:
    """The terminal handler pops the entry BEFORE waking the waiter, so a
    duplicate ORDER_FILLED finds no pending entry and is ignored —
    on_order_filled cannot double-fire."""
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
    )

    api = _fresh_api(monkeypatch)
    FILLED = ProtoOAExecutionType.Value("ORDER_FILLED")
    fired: list = []
    api.register_order_callback(
        "on_order_filled", lambda ns, p: fired.append((ns, p))
    )

    holder: dict = {}
    t = _start_order(api, holder)
    coid = next(iter(api._pending))
    handler = api._session.handlers[2126][-1]

    payload = _exec_payload(coid, FILLED, position_id=777, raw_price=1.08551)
    handler(payload)
    handler(payload)  # duplicate terminal — entry already popped
    t.join(5)
    assert not t.is_alive()
    assert holder["res"]["status"] == "filled"
    assert len(fired) == 1, "duplicate terminal event double-fired"


# ── rin-r1 LOW-1: reconnect sweep + session wiring ────────────────────


def test_on_reconnect_clears_cache_and_resolves_pending_indeterminate(
    monkeypatch,
) -> None:
    api = _fresh_api(monkeypatch)
    api._symbol_ids = {"EURUSD": 3, "USDJPY": 5}
    evt = threading.Event()
    api._pending["bk-abc"] = {
        "event": evt, "result": None, "accepted": True,
        "_client_order_id": "bk-abc",
    }
    api.on_reconnect()
    assert api._symbol_ids == {}, "symbol cache must clear on reconnect"
    assert api._pending == {}, "pending entries must clear on reconnect"
    assert evt.is_set(), "waiter must be woken by the sweep"


def test_on_reconnect_wakes_waiter_with_indeterminate_verdict(
    monkeypatch,
) -> None:
    """An in-flight send_order at drop time resolves INDETERMINATE
    immediately (fate on the dropped connection unknown — never a
    fabricated fill), not after the full timeout."""
    api = _fresh_api(monkeypatch)
    api._symbol_ids = {"EURUSD": 3}

    holder: dict = {}

    def run() -> None:
        holder["res"] = api.send_order(
            "EURUSD", "buy", "limit", 0.01, price=1.0855,
            sl=1.08, tp=1.09, timeout=25.0,
        )

    t = threading.Thread(target=run)
    t.start()
    deadline = time.time() + 2
    while time.time() < deadline and not api._pending:
        time.sleep(0.005)
    assert api._pending

    api.on_reconnect()
    t.join(5)
    assert not t.is_alive(), "reconnect sweep did not wake the waiter"
    res = holder["res"]
    assert res["status"] == "submitted"
    assert res["reason"] == "indeterminate_connection_lost"
    assert api._pending == {}
    assert api._symbol_ids == {}


def test_session_tcp_disconnect_wires_on_reconnect() -> None:
    """rin-r1 LOW-1: the observable reconnect hook (cTraderSession.
    _on_tcp_disconnected) calls SessionOrderApi.on_reconnect()."""
    from adapters.ctrader.protocols import SessionState
    from adapters.ctrader.session import cTraderSession

    calls: list = []

    class _ProbeOrderApi:
        def on_reconnect(self) -> None:
            calls.append(True)

    class _ProbeSession(cTraderSession):
        def __init__(self) -> None:  # noqa: D107 — wire only reconnect state
            self._state = SessionState.SUBSCRIBED
            self._state_lock = threading.Lock()
            self._tcp_connected = threading.Event()
            self._order_api = _ProbeOrderApi()

    probe = _ProbeSession()
    assert probe.is_operational
    probe._on_tcp_disconnected(reason="unit-probe")
    assert calls == [True], "drop hook did not sweep the order API"
    assert probe._state == SessionState.RECONNECTING

    # No order API (lazily-created, never used): drop stays clean.
    class _BareSession(cTraderSession):
        def __init__(self) -> None:  # noqa: D107
            self._state = SessionState.CONNECTED
            self._state_lock = threading.Lock()
            self._tcp_connected = threading.Event()
            self._order_api = None

    bare = _BareSession()
    bare._on_tcp_disconnected(reason="unit-probe-bare")  # must not raise


# ── Card 0b27abc1: close_position ─────────────────────────────────────────


def _start_close(api: SessionOrderApi, holder: dict, position_id: int = 777,
                 volume_lots: float = 0.01, *, timeout: float = 5.0) -> threading.Thread:
    """close_position on a thread + wait for pending-close registration."""

    def run() -> None:
        holder["res"] = api.close_position(position_id, volume_lots, timeout=timeout)

    t = threading.Thread(target=run)
    t.start()
    deadline = time.time() + 2
    while time.time() < deadline and not api._pending_closes:
        time.sleep(0.005)
    assert api._pending_closes, "close never registered pending"
    return t


def _close_exec_payload(exec_type: int, *, position_id: int = 777,
                        raw_price: float = 1.08551) -> SimpleNamespace:
    """Execution event for a close: no clientOrderId echo, positionId only."""
    return SimpleNamespace(
        order=SimpleNamespace(clientOrderId="", orderId=900001,
                              positionId=position_id),
        position=SimpleNamespace(positionId=position_id, price=raw_price),
        deal=SimpleNamespace(executionPrice=0),
        executionType=exec_type,
        errorCode="",
        description="",
    )


def test_close_position_validation(monkeypatch) -> None:
    """Bad shape raises ValueError BEFORE any request is built/sent."""
    api = _fresh_api(monkeypatch)
    for bad_pid in (0, -1, "777", 7.7, None, True):
        with pytest.raises(ValueError):
            api.close_position(bad_pid, 0.01)
    for bad_vol in (0, -0.01, "x", None):
        with pytest.raises(ValueError):
            api.close_position(777, bad_vol)
    assert api._pending_closes == {}, "rejected shape must not register pending"
    assert api._session.sent == [], "rejected shape must not send"


def test_close_position_rejects_infinite_volume(monkeypatch) -> None:
    """rin r1 LOW-1: +inf passed ``not lots > 0`` and OverflowError'd at
    int(round(inf * 10**7)) — it must be a loud ValueError instead,
    with no request sent and no pending registered."""
    api = _fresh_api(monkeypatch)
    with pytest.raises(ValueError):
        api.close_position(777, float("inf"))
    assert api._pending_closes == {}, "rejected shape must not register pending"
    assert api._session.sent == [], "rejected shape must not send"


def test_close_position_req_construction(api: SessionOrderApi, session: FakeSession) -> None:
    """ProtoOAClosePositionReq carries account id, positionId and the
    per-symbol lots→wire volume scale (r3: wire = lots × lotSize — 10^5
    FX majors; the ×10^7 proto-cents ruling is REVERSED). The reconcile
    round-trip precedes the close (full-close equality guard)."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOAClosePositionReq

    result = api.close_position(777, 0.01, timeout=0.1)
    reqs = [r for r, _ in session.sent if isinstance(r, ProtoOAClosePositionReq)]
    assert reqs, "no ProtoOAClosePositionReq was sent"
    reconcile_reqs = [
        r for r, _ in session.sent if isinstance(r, ProtoOAReconcileReq)
    ]
    assert len(reconcile_reqs) == 1, "close must ride exactly ONE reconcile"
    req = reqs[-1]
    assert req.ctidTraderAccountId == _ACCOUNT_ID
    assert req.positionId == 777
    assert req.volume == 1_000  # 0.01 lots × 100_000 (EURUSD lotSize, r3)
    # send msg_id names the operation: close-<position_id>
    assert any(mid == "close-777" for _, mid in session.sent)
    # No execution event within 0.1s → indeterminate submitted verdict,
    # same shape as send_order (close-named order_id, position_id set).
    assert result["status"] == "submitted"
    assert result["accepted"] is True
    assert result["reason"] == "indeterminate_no_execution_event"
    assert result["order_id"] == "close-777"
    assert result["position_id"] == 777
    assert api._pending_closes == {}, "timeout must pop the pending close"


def test_close_position_filled_event_resolves(monkeypatch, caplog) -> None:
    """ORDER_FILLED(3) carrying positionId (no clientOrderId) resolves the
    pending close: filled verdict, order_id=close-<pid>, NO terminal
    callback fanout (closes are not hub-attributed open orders), and a
    LOUD terminal verdict log line (r3 — the 09:38Z rejection was
    invisible in broker logs)."""
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
    )

    api = _fresh_api(monkeypatch)
    FILLED = ProtoOAExecutionType.Value("ORDER_FILLED")
    fired: list = []
    api.register_order_callback(
        "on_order_filled", lambda ns, p: fired.append((ns, p))
    )
    import logging
    with caplog.at_level(logging.INFO):  # INFO emission gate (root default WARNING)
        holder: dict = {}
        t = _start_close(api, holder, position_id=777)
        handler = api._session.handlers[2126][-1]

        handler(_close_exec_payload(FILLED, position_id=777, raw_price=1.08551))
    t.join(5)
    assert not t.is_alive(), "terminal FILLED never resolved the close waiter"
    res = holder["res"]
    assert res["status"] == "filled"
    assert res["accepted"] is True
    assert res["order_id"] == "close-777"
    assert res["position_id"] == 777
    assert res["filled_price"] == pytest.approx(1.08551)
    assert res["reason"] == ""
    assert api._pending_closes == {}, "terminal event must pop the pending close"
    assert fired == [], "close fill must NOT fire the open-order callback"
    # r3: terminal close verdicts are logged (INFO).
    assert any(
        "close-777 terminal: status=filled" in r.getMessage()
        for r in caplog.records if r.levelno == logging.INFO
    ), "terminal close fill verdict not logged"


def test_close_position_progress_then_rejected(monkeypatch) -> None:
    """ACCEPTED(2) is PROGRESS on a pending close too (entry stays, result
    unset); a REJECTED execution event then resolves rejected with the
    errorCode+description reason."""
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
    )

    api = _fresh_api(monkeypatch)
    ACCEPTED = ProtoOAExecutionType.Value("ORDER_ACCEPTED")
    REJECTED = ProtoOAExecutionType.Value("ORDER_REJECTED")

    holder: dict = {}
    t = _start_close(api, holder, position_id=777)
    handler = api._session.handlers[2126][-1]

    handler(_close_exec_payload(ACCEPTED, position_id=777))
    time.sleep(0.1)
    assert holder == {}, "ACCEPTED woke the close waiter (must be progress-only)"
    entry = api._pending_closes.get(777)
    assert entry is not None and entry["result"] is None
    assert entry["accepted"] is True, "progress state not recorded on close entry"

    payload = _close_exec_payload(REJECTED, position_id=777)
    payload.errorCode = "TRADING_BAD_VOLUME"
    payload.description = "volume smaller than minimum"
    handler(payload)
    t.join(5)
    assert not t.is_alive()
    res = holder["res"]
    assert res["status"] == "rejected"
    assert res["accepted"] is False
    assert res["order_id"] == "close-777"
    assert res["position_id"] == 777
    assert "TRADING_BAD_VOLUME" in res["reason"]
    assert api._pending_closes == {}


def test_close_position_order_error_event_resolves(monkeypatch, caplog) -> None:
    """ProtoOAOrderErrorEvent (payload 2132) carries positionId — it must
    resolve a pending close even though the open-order correlation
    (_match_pending) misses."""
    from types import SimpleNamespace as NS

    api = _fresh_api(monkeypatch)
    fired: list = []
    api.register_order_callback(
        "on_order_rejected", lambda ns, p: fired.append((ns, p))
    )
    import logging
    with caplog.at_level(logging.INFO):  # INFO emission gate (root default WARNING)
        holder: dict = {}
        t = _start_close(api, holder, position_id=777)
        error_handler = api._session.handlers[2132][-1]

        error_handler(NS(
            orderId=900001, positionId=777,
            errorCode="POSITION_NOT_FOUND", description="position already closed",
        ))
    t.join(5)
    assert not t.is_alive(), "order error never resolved the close waiter"
    res = holder["res"]
    assert res["status"] == "rejected"
    assert res["accepted"] is False
    assert res["order_id"] == "close-777"
    assert res["position_id"] == 777
    assert "POSITION_NOT_FOUND" in res["reason"]
    assert api._pending_closes == {}
    assert fired == [], "close reject must NOT fire the open-order callback"
    # r3: terminal close verdicts are logged (INFO) — this is the exact
    # invisibility that hid today's TRADING_BAD_VOLUME close rejection.
    assert any(
        "close-777 terminal: status=rejected" in r.getMessage()
        and "POSITION_NOT_FOUND" in r.getMessage()
        for r in caplog.records if r.levelno == logging.INFO
    ), "terminal close rejection verdict not logged"


def test_close_and_open_correlation_do_not_cross(monkeypatch) -> None:
    """An open order's execution event must NOT resolve a pending close
    and vice versa: maps are keyed differently (clientOrderId vs
    positionId) and checked in that order."""
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
    )

    api = _fresh_api(monkeypatch)
    FILLED = ProtoOAExecutionType.Value("ORDER_FILLED")
    handler = api._session.handlers[2126][-1]

    # Pending CLOSE on position 777.
    close_holder: dict = {}
    close_t = _start_close(api, close_holder, position_id=777)

    # A pending OPEN order whose fill event carries positionId=777 too
    # (the close of 777 could echo 777): the echoed clientOrderId wins.
    order_holder: dict = {}
    order_t = _start_order(api, order_holder)
    coid = next(iter(api._pending))

    handler(_exec_payload(coid, FILLED, position_id=777, raw_price=1.08551))
    order_t.join(5)
    close_t.join(0.3)
    assert not order_t.is_alive()
    assert order_holder["res"]["status"] == "filled"
    assert order_holder["res"]["order_id"] == coid
    # The close entry must remain pending — the open order's event was
    # correlated by its clientOrderId, NOT hijacked into _pending_closes.
    assert 777 in api._pending_closes, "close entry was wrongly consumed"
    assert close_t.is_alive(), "close waiter woke on someone else's fill"

    # Now the terminal close event lands and resolves ONLY the close.
    handler(_close_exec_payload(FILLED, position_id=777, raw_price=1.08660))
    close_t.join(5)
    assert not close_t.is_alive()
    assert close_holder["res"]["status"] == "filled"
    assert close_holder["res"]["filled_price"] == pytest.approx(1.08660)
    assert api._pending_closes == {}


def test_on_reconnect_sweeps_pending_closes(monkeypatch) -> None:
    """Reconnect sweep: pending closes resolve INDETERMINATE (never a
    fabricated fill) and their waiters wake immediately — mirroring
    _pending's sweep semantics."""
    api = _fresh_api(monkeypatch)
    evt = threading.Event()
    api._pending_closes[777] = {
        "event": evt, "result": None, "accepted": True,
        "_position_id": 777,
    }
    api.on_reconnect()
    assert api._pending_closes == {}, "pending closes must clear on reconnect"
    assert evt.is_set(), "close waiter must be woken by the sweep"

    # In-flight close_position at drop time → indeterminate verdict.
    # r3: the sweep cleared the lot-size cache too (production re-fills it
    # on the next symbols round-trip) — re-seed the id-keyed entry so the
    # close's reconcile path resolves its scale.
    api._symbol_lots = {3: 100_000}
    holder: dict = {}
    t = _start_close(api, holder, position_id=888, timeout=25.0)
    api.on_reconnect()
    t.join(5)
    assert not t.is_alive(), "reconnect sweep did not wake the close waiter"
    res = holder["res"]
    assert res["status"] == "submitted"
    assert res["reason"] == "indeterminate_connection_lost"
    assert res["order_id"] == "close-888"
    assert api._pending_closes == {}


# ── Card 0b27abc1 r3: SEV-1 per-symbol wire volume scale ───────────────────
# Ground truth (live fills 09:25-09:30Z): wire = lots × lotSize (10^5 FX
# majors, 100 XAUUSD, 5_000 XAGUSD) — the ×10^7 ruling is REVERSED.


def _gold_api(monkeypatch) -> tuple[SessionOrderApi, FakeSession]:
    """Fresh API seeded for gold: XAUUSD lotSize=100, position 888 =
    0.5 lots (wire 50). Reconcile payload passes through identity extract
    (FakeSession returns ready-made payload namespaces)."""
    import adapters.ctrader.broker_order_state as boa

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(lambda m: m))
    session = FakeSession(
        {"EURUSD": 3, "XAUUSD": 7},
        positions={888: (7, 50), 777: (3, 1_000)},
    )
    api = SessionOrderApi(session, 12345)
    api._symbol_ids = {"EURUSD": 3, "XAUUSD": 7}
    api._symbol_lots = {
        "EURUSD": 100_000, "XAUUSD": 100, 3: 100_000, 7: 100,
    }
    api._symbol_digits = {"EURUSD": 5, "XAUUSD": 2}
    return api, session


def test_send_order_fx_wire_volume_074_lots(api: SessionOrderApi,
                                            session: FakeSession) -> None:
    """FX ground truth: 0.74 lots USDJPY → 74_000 wire (74 lots at the
    old ×10^7 scale this exact request filled 74 lots USDJPY live)."""
    api.send_order("USDJPY", "buy", "market", 0.74, sl=155.0, tp=156.0,
                   timeout=0.1)
    req = _new_order_req(session)
    assert req.symbolId == 5
    assert req.volume == 74_000


def test_send_order_gold_wire_volume_half_lot(monkeypatch) -> None:
    """Metals ground truth: 0.5 lots XAUUSD → 50 wire units (lotSize=100),
    NOT 5_000_000 (×10^7) and NOT 50_000 (/10^5 FX scale)."""
    api, session = _gold_api(monkeypatch)
    api.send_order("XAUUSD", "buy", "market", 0.5, sl=2600.0, tp=2700.0,
                   timeout=0.1)
    req = _new_order_req(session)
    assert req.symbolId == 7
    assert req.volume == 50


def test_send_order_missing_lot_size_fails_closed(monkeypatch) -> None:
    """Cold lot-size cache (symbol resolved, no lotSize) → loud
    BrokerBadRequestError; NOTHING sent, nothing pending. (r4 HIGH-1
    scope is close_position only — send_order's _resolve_symbol_id
    already round-trips and fills lots when its id cache is cold; a
    cold-lots/hot-ids state is test-seeded and refuses as before.)"""
    from ctrader_broker.errors import BrokerBadRequestError

    import adapters.ctrader.broker_order_state as boa
    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(lambda m: m))
    session = FakeSession({"EURUSD": 3})
    api = SessionOrderApi(session, 12345)
    api._symbol_ids = {"EURUSD": 3}   # id known...
    api._symbol_lots = {}             # ...but lotSize never resolved
    with pytest.raises(BrokerBadRequestError, match="wire lot size unresolved"):
        api.send_order("EURUSD", "buy", "market", 0.01, sl=1.0, tp=1.1)
    assert not [r for r, _ in session.sent
                if isinstance(r, ProtoOANewOrderReq)], "order sent despite " \
        "unresolved lot size"
    assert api._pending == {}, "failed resolution must not register pending"


def test_close_with_symbol_uses_per_symbol_scale(monkeypatch) -> None:
    """Close WITH symbol: the name-keyed per-symbol scale drives the wire
    volume (gold 0.5 lots → 50 wire, matching the position's true volume)."""
    api, session = _gold_api(monkeypatch)
    result = api.close_position(888, 0.5, symbol="XAUUSD", timeout=0.1)
    reqs = [r for r, _ in session.sent if isinstance(r, ProtoOAClosePositionReq)]
    assert reqs and reqs[-1].positionId == 888
    assert reqs[-1].volume == 50
    assert result["order_id"] == "close-888"


def test_close_reconcile_fallback_resolves_symbol_and_volume(monkeypatch) -> None:
    """Close WITHOUT symbol: ONE ProtoOAReconcileReq resolves the
    position's symbolId + true wire volume; the lot size comes from the
    ID-keyed cache; the full-close equality passes on exact volume."""
    import adapters.ctrader.broker_order_state as boa
    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(lambda m: m))
    session = FakeSession({"EURUSD": 3}, positions={777: (3, 1_000)})
    api = SessionOrderApi(session, 12345)
    # ONLY the id-keyed entry (reconcile path must not need names).
    api._symbol_lots = {3: 100_000}
    result = api.close_position(777, 0.01, timeout=0.1)
    reconcile_reqs = [
        r for r, _ in session.sent if isinstance(r, ProtoOAReconcileReq)
    ]
    assert len(reconcile_reqs) == 1, "exactly ONE reconcile round-trip"
    close_reqs = [
        r for r, _ in session.sent if isinstance(r, ProtoOAClosePositionReq)
    ]
    assert close_reqs and close_reqs[-1].volume == 1_000
    assert result["order_id"] == "close-777"


def test_close_reconcile_missing_lot_size_fails_closed(monkeypatch) -> None:
    """Reconcile resolves the position but no usable lotSize anywhere →
    ONE self-heal symbols round-trip fires (r4 HIGH-1), then the truthful
    BrokerBadRequestError (fail-closed, nothing sent)."""
    from ctrader_broker.errors import BrokerBadRequestError

    import adapters.ctrader.broker_order_state as boa

    def fake_extract(message):
        if getattr(message, "_fake", None) == "res":
            # Catalog answers, but EURUSD carries lotSize=0 — unusable.
            return FakeSymbolsPayload({"EURUSD": 3}, lots={"EURUSD": 0})
        return message  # identity: reconcile payloads are ready-made

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(fake_extract))
    session = FakeSession({"EURUSD": 3}, positions={777: (3, 1_000)},
                          detail_lots={3: 0})  # details unprovable too
    api = SessionOrderApi(session, 12345)
    api._symbol_lots = {}  # cold cache
    with pytest.raises(BrokerBadRequestError, match="no usable lotSize"):
        api.close_position(777, 0.01)
    kinds = [
        type(r).__name__ for r, _ in session.sent
        if isinstance(r, (ProtoOAReconcileReq, ProtoOASymbolsListReq,
                          ProtoOASymbolByIdReq))
    ]
    assert kinds == ["ProtoOAReconcileReq", "ProtoOASymbolsListReq",
                     "ProtoOASymbolByIdReq"], \
        f"reconcile, self-heal symbols, detail round-trip, got {kinds}"
    assert not [r for r, _ in session.sent
                if isinstance(r, ProtoOAClosePositionReq)]
    assert api._pending_closes == {}


def test_close_cold_cache_self_heals_via_symbols_round_trip(monkeypatch) -> None:
    """r4 HIGH-1: fresh-daemon cold caches (BOTH spaces empty — the NORMAL
    post-restart state) — close_position must self-heal: reconcile
    resolves symbolId, the id-keyed lot miss fires ONE
    ProtoOASymbolsListReq filling BOTH cache spaces, then the close
    proceeds at the per-symbol scale (gold 0.5 lots → 50 wire)."""
    import adapters.ctrader.broker_order_state as boa

    def fake_extract(message):
        if getattr(message, "_fake", None) == "res":
            return FakeSymbolsPayload(
                {"EURUSD": 3, "XAUUSD": 7},
                lots={"EURUSD": 100_000, "XAUUSD": 100},
            )
        return message  # identity: reconcile payloads are ready-made

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(fake_extract))
    session = FakeSession(
        {"EURUSD": 3, "XAUUSD": 7}, positions={888: (7, 50)},
    )
    api = SessionOrderApi(session, 12345)  # NO cache seeding: post-restart
    assert api._symbol_ids == {} and api._symbol_lots == {}
    result = api.close_position(888, 0.5, timeout=0.1)
    kinds = [type(r).__name__ for r, _ in session.sent]
    assert kinds == ["ProtoOAReconcileReq", "ProtoOASymbolsListReq",
                     "ProtoOAClosePositionReq"], \
        f"reconcile → ONE symbols round-trip → close, got {kinds}"
    # The ONE round-trip filled BOTH cache spaces (name AND id keys):
    assert api._symbol_lots.get(7) == 100
    assert api._symbol_lots.get("XAUUSD") == 100
    reqs = [r for r, _ in session.sent if isinstance(r, ProtoOAClosePositionReq)]
    assert reqs and reqs[-1].positionId == 888
    assert reqs[-1].volume == 50, "per-symbol gold scale (lotSize=100)"
    assert result["order_id"] == "close-888"


def test_close_full_close_guard_raises_without_symbol(monkeypatch) -> None:
    """Requested lots != position's actual lots (reconcile-derived) →
    request-shape error (BrokerBadRequestError); nothing sent, nothing
    pending — no accidental partial close."""
    from ctrader_broker.errors import BrokerBadRequestError

    api, session = _gold_api(monkeypatch)
    with pytest.raises(BrokerBadRequestError, match="close volume mismatch"):
        api.close_position(888, 0.25)  # actual: 0.5 lots (wire 50)
    assert not [r for r, _ in session.sent
                if isinstance(r, ProtoOAClosePositionReq)]
    assert api._pending_closes == {}


def test_close_guard_warns_not_raises_with_symbol(monkeypatch, caplog) -> None:
    """Explicit-symbol path: the requested volume may carry the relay's
    universal /10^5 scale which disagrees with per-symbol lotSize for
    non-FX — the guard logs a LOUD WARNING and proceeds (mirrors the ops
    script's own warning posture; never a silent partial close)."""
    import logging

    api, session = _gold_api(monkeypatch)
    with caplog.at_level(logging.WARNING):
        result = api.close_position(888, 0.01, symbol="XAUUSD",  # junk vs
                                    timeout=0.1)                 # 0.5 actual
    assert any(
        "close volume mismatch" in r.getMessage()
        for r in caplog.records if r.levelno == logging.WARNING
    ), "mismatch on the explicit-symbol path must WARN loud"
    reqs = [r for r, _ in session.sent if isinstance(r, ProtoOAClosePositionReq)]
    # 0.01 × 100 = 1 wire — positive, so the r4 wire guard lets it through
    # (the broker, not this adapter, rejects the junk volume).
    assert reqs and reqs[-1].volume == 1
    assert result["order_id"] == "close-888"


def test_send_order_non_positive_wire_volume_refused(monkeypatch) -> None:
    """r4 LOW-1: banker's rounding — gold 0.005 lots × lotSize 100 = 0.5 →
    round(0.5) = 0 — must REFUSE, never send a zero-volume order."""
    from ctrader_broker.errors import BrokerBadRequestError

    api, session = _gold_api(monkeypatch)
    with pytest.raises(BrokerBadRequestError, match="non-positive wire volume"):
        api.send_order("XAUUSD", "buy", "market", 0.005, sl=2600.0, tp=2700.0)
    assert not [r for r, _ in session.sent
                if isinstance(r, ProtoOANewOrderReq)]
    assert api._pending == {}


def test_close_non_positive_wire_volume_refused(monkeypatch, caplog) -> None:
    """r4 LOW-1: the close site refuses too — 0.001 lots × 100 = 0.1 →
    wire 0 — even on the explicit-symbol path (mismatch first warns,
    then the wire guard raises; nothing sent)."""
    from ctrader_broker.errors import BrokerBadRequestError

    import logging

    api, session = _gold_api(monkeypatch)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(BrokerBadRequestError,
                           match="non-positive wire volume"):
            api.close_position(888, 0.001, symbol="XAUUSD", timeout=0.1)
    assert not [r for r, _ in session.sent
                if isinstance(r, ProtoOAClosePositionReq)]
    assert api._pending_closes == {}


def test_close_position_missing_from_reconcile_fails_closed(monkeypatch) -> None:
    """positionId absent from the reconcile payload → BrokerBadRequestError
    (fail-closed, nothing sent) — never a close against a guessed/ghost
    position."""
    from ctrader_broker.errors import BrokerBadRequestError

    import adapters.ctrader.broker_order_state as boa
    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(lambda m: m))
    session = FakeSession({"EURUSD": 3}, positions={})
    api = SessionOrderApi(session, 12345)
    api._symbol_lots = {3: 100_000}
    with pytest.raises(BrokerBadRequestError, match="not found"):
        api.close_position(999, 0.01)
    assert not [r for r, _ in session.sent
                if isinstance(r, ProtoOAClosePositionReq)]
    assert api._pending_closes == {}


def test_reconcile_timeout_fails_closed(monkeypatch) -> None:
    """Reconcile send returning None (sync timeout) → TimeoutError, no
    close request built or sent."""
    import adapters.ctrader.broker_order_state as boa
    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(lambda m: m))

    class _DeadSession(FakeSession):
        def send(self, req, client_msg_id, timeout=30):
            if isinstance(req, ProtoOAReconcileReq):
                return None  # sync timeout
            return super().send(req, client_msg_id, timeout=timeout)

    api = SessionOrderApi(_DeadSession({"EURUSD": 3}), 12345)
    api._symbol_lots = {3: 100_000}
    with pytest.raises(TimeoutError, match="ProtoOAReconcileReq timed out"):
        api.close_position(777, 0.01)
    assert not [r for r, _ in api._session.sent
                if isinstance(r, ProtoOAClosePositionReq)]


def test_on_reconnect_clears_lot_size_cache(monkeypatch) -> None:
    """r3: the lot-size cache shares _symbol_ids' reconnect lifecycle —
    stale wire scale must never survive a fresh connection."""
    api = _fresh_api(monkeypatch)
    api.on_reconnect()
    assert api._symbol_lots == {}, "lot-size cache must clear on reconnect"


# ── Card 787e1cae: cold-catalog startup pre-fetch + instrumentation ────────


def test_prefetch_symbol_catalog_warms_caches(session: FakeSession,
                                              monkeypatch) -> None:
    """Prefetch fills BOTH cache spaces; the first send_order afterwards
    sends NO catalog round-trip (only the NewOrderReq)."""
    import adapters.ctrader.broker_order_state as boa

    def fake_extract(message):
        if getattr(message, "_fake", None) == "res":
            return FakeSymbolsPayload(session.symbol_pairs)
        return message

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(fake_extract))
    api = SessionOrderApi(session, _ACCOUNT_ID)
    assert api.prefetch_symbol_catalog() is True
    assert api._symbol_ids["EURUSD"] == 3
    assert api._symbol_lots["EURUSD"] == 100_000
    assert api._symbol_lots[3] == 100_000
    assert api.catalog_fetch_count == 1
    list_reqs = [r for r, _ in session.sent
                 if isinstance(r, ProtoOASymbolsListReq)]
    assert len(list_reqs) == 1
    # Warm path: the first order pays ZERO catalog round-trips.
    api.send_order("EURUSD", "buy", "market", 0.01, sl=1.08, tp=1.09,
                   timeout=0.1)
    list_reqs = [r for r, _ in session.sent
                 if isinstance(r, ProtoOASymbolsListReq)]
    assert len(list_reqs) == 1, "warm send_order must not re-fetch catalog"
    assert _new_order_req(session).symbolId == 3


def test_prefetch_contained_on_failure(monkeypatch, caplog) -> None:
    """A failed warm NEVER raises: loud warning + False, self-heal
    backstop untouched (connect path must live)."""

    class DeadSession(FakeSession):
        def send(self, req, client_msg_id, timeout=30):
            if isinstance(req, ProtoOASymbolsListReq):
                raise TimeoutError("symbols round-trip hung (demo drift)")
            return super().send(req, client_msg_id, timeout)

    api = SessionOrderApi(DeadSession({"EURUSD": 3}), 12345)
    assert api.prefetch_symbol_catalog() is False
    assert "catalog prefetch failed" in caplog.text
    assert api._symbol_ids == {}


def test_catalog_cold_fill_instrumentation(session: FakeSession,
                                           monkeypatch, caplog) -> None:
    """First successful fill records cold-fill latency + construction-
    relative T+ evidence; subsequent fills log as refreshes, never
    overwrite the cold line."""
    import logging

    import adapters.ctrader.broker_order_state as boa

    caplog.set_level(logging.INFO, logger="ayumi.broker.broker_order_state")

    def fake_extract(message):
        if getattr(message, "_fake", None) == "res":
            return FakeSymbolsPayload(session.symbol_pairs)
        return message

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(fake_extract))
    api = SessionOrderApi(session, _ACCOUNT_ID)
    assert api.catalog_cold_fill_s is None
    assert api.prefetch_symbol_catalog() is True
    cold_s = api.catalog_cold_fill_s
    t_plus = api.catalog_fill_after_construction_s
    assert cold_s is not None and cold_s >= 0.0
    assert t_plus is not None and t_plus >= cold_s
    assert "catalog cold-fill" in caplog.text
    # Second fetch = refresh; cold evidence immutable.
    api.prefetch_symbol_catalog()
    assert api.catalog_fetch_count == 2
    assert api.catalog_cold_fill_s == cold_s
    assert api.catalog_fill_after_construction_s == t_plus


def test_on_reconnect_then_prefetch_rew_warm_caches(session: FakeSession,
                                                   monkeypatch) -> None:
    """Post-reconnect re-attach prefetch re-fills cleared caches (the
    session_owner wiring calls prefetch on EVERY successful connect)."""
    import adapters.ctrader.broker_order_state as boa

    def fake_extract(message):
        if getattr(message, "_fake", None) == "res":
            return FakeSymbolsPayload(session.symbol_pairs)
        return message

    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(fake_extract))
    api = SessionOrderApi(session, _ACCOUNT_ID)
    assert api.prefetch_symbol_catalog() is True
    api.on_reconnect()
    assert api._symbol_ids == {}
    assert api.prefetch_symbol_catalog() is True
    assert api._symbol_ids["EURUSD"] == 3
