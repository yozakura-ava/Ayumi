"""Card af0b0301 (m1 repro) — broker fill-ack gap: intent idempotency +
late-terminal relay + clean-shutdown waiter resolution.

Repro contract (RED on pre-card code, GREEN after m2):

(a) DUPLICATE ROUTING: an order intent retried after an indeterminate
    25s-style timeout used to carry a FRESH ``bk-<uuid>`` clientOrderId per
    ``send_order`` call — every retry routed a SECOND ProtoOANewOrderReq /
    ProtoOAClosePositionReq on the wire (T0 evidence: USDJPY opened 3× at
    an exact 30s cadence, closes routed twice 6min apart). Target: a
    retried intent reuses a stable ``intent_id``; the broker routes the
    request EXACTLY ONCE and hands every later same-id call the
    awaited/recorded verdict.

(b) LATE-TERMINAL LOSS: the waiter-timeout path POPPED the pending entry,
    so the terminal execution/error event that arrived after the wait
    expired correlated to NOTHING — the sender never learned the
    fill/reject + position_id (T0: roster hung waiting on unacked events,
    SIGKILLed at stop-sigterm timeout). Target: the intent entry survives
    the waiter timeout; the late terminal event records the verdict on it
    (relay callbacks fire exactly once) and a retried same-id call returns
    the resolved verdict.

(c) SHUTDOWN HANG: in-flight waiters blocked SIGTERM teardown (stop-sigterm
    timeout → SIGKILL). Target: ``SessionOrderApi.shutdown()`` resolves
    every pending waiter immediately with an explicit indeterminate-shutdown
    verdict (never a fabricated fill) and clears the pending maps.

RULE #1 (b761beaf): fake session only — no transport, no credentials.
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
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    ProtoOAExecutionType,
)

_ACCOUNT_ID = 12345
_OPEN_ARGS = ("USDJPY", "buy", "market", 0.01)
_OPEN_KW = {"sl": 155.0, "tp": 156.0}


class FakeSymbolsPayload:
    def __init__(self, pairs: dict[str, int]) -> None:
        self.symbol = [
            SimpleNamespace(symbolName=name, symbolId=sid, lotSize=100_000)
            for name, sid in pairs.items()
        ]


class FakeSession:
    """Duck-typed cTraderSession: captures handlers + sent requests.

    NewOrderReq/ClosePositionReq get NO sync ack (the execution event
    drives the verdict) — production semantics the API must handle.
    """

    def __init__(self, symbol_pairs: dict[str, int],
                 positions: dict[int, tuple[int, int]] | None = None) -> None:
        self.symbol_pairs = symbol_pairs
        self.positions = positions if positions is not None else {
            777: (5, 1_000),  # USDJPY 0.01 lots
        }
        self.handlers: dict[int, list] = {}
        self.sent: list[tuple[object, str]] = []

    def register_message_handler(self, payload_type, handler) -> None:
        self.handlers.setdefault(payload_type, []).append(handler)

    def send(self, req, client_msg_id, timeout=30):
        self.sent.append((req, client_msg_id))
        if isinstance(req, ProtoOAReconcileReq):
            return SimpleNamespace(position=[
                SimpleNamespace(
                    positionId=pid,
                    tradeData=SimpleNamespace(symbolId=sid, volume=vol),
                )
                for pid, (sid, vol) in self.positions.items()
            ])
        return SimpleNamespace(_fake="res")  # SymbolsListReq etc.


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
    # Seam (card b761beaf): seed the caches so the order path skips the
    # resolution round-trips unless the resolution itself is under test.
    api._symbol_ids = {"EURUSD": 3, "USDJPY": 5}
    api._symbol_lots = {
        "EURUSD": 100_000, "USDJPY": 100_000,
        3: 100_000, 5: 100_000,
    }
    api._symbol_digits = {"EURUSD": 5, "USDJPY": 3}
    return api


def _new_order_reqs(session: FakeSession) -> list[ProtoOANewOrderReq]:
    return [r for r, _ in session.sent if isinstance(r, ProtoOANewOrderReq)]


def _close_reqs(session: FakeSession) -> list[ProtoOAClosePositionReq]:
    return [r for r, _ in session.sent if isinstance(r, ProtoOAClosePositionReq)]


def _exec_payload(coid: str, exec_type: int, *, position_id: int = 555,
                  raw_price: float = 1.58551) -> SimpleNamespace:
    return SimpleNamespace(
        order=SimpleNamespace(clientOrderId=coid, orderId=900001,
                              positionId=position_id),
        position=SimpleNamespace(positionId=position_id, price=raw_price),
        deal=SimpleNamespace(executionPrice=0),
        executionType=exec_type,
        errorCode="",
        description="",
    )


def _close_exec_payload(exec_type: int, *, position_id: int = 777,
                        raw_price: float = 1.58551) -> SimpleNamespace:
    """Close fill event: no clientOrderId echo, positionId only."""
    return SimpleNamespace(
        order=SimpleNamespace(clientOrderId="", orderId=900001,
                              positionId=position_id),
        position=SimpleNamespace(positionId=position_id, price=raw_price),
        deal=SimpleNamespace(executionPrice=0),
        executionType=exec_type,
        errorCode="",
        description="",
    )


# ── (a) indeterminate-timeout retry must NOT route a duplicate ──────────────


def test_indeterminate_retry_same_intent_routes_no_duplicate(api, session):
    """REPRO (a): two send_order calls carrying the SAME intent id — the
    retry after an indeterminate timeout — must route exactly ONE
    ProtoOANewOrderReq. The second call returns the awaited verdict for
    the SAME order (same order_id), never a fresh bk-<uuid> request."""
    r1 = api.send_order(*_OPEN_ARGS, timeout=0.15, intent_id="intent-open-1",
                        **_OPEN_KW)
    assert r1["status"] == "submitted"
    assert r1["reason"] == "indeterminate_no_execution_event"
    assert len(_new_order_reqs(session)) == 1

    # The retry: same trade intent, same id — must NOT build/send again.
    r2 = api.send_order(*_OPEN_ARGS, timeout=0.5, intent_id="intent-open-1",
                        **_OPEN_KW)
    assert len(_new_order_reqs(session)) == 1, (
        "indeterminate-timeout retry routed a DUPLICATE broker order — "
        f"{len(_new_order_reqs(session))} ProtoOANewOrderReq on the wire"
    )
    assert r2["order_id"] == r1["order_id"], (
        "retry minted a fresh clientOrderId — the broker cannot correlate "
        "the retry with the original intent"
    )
    assert r2["status"] == "submitted"
    assert r2["reason"] == "indeterminate_no_execution_event"


def test_distinct_intents_route_independently(api, session):
    """GUARD: two DIFFERENT intent ids are two trade intents — each routes
    its own wire request (dedupe must not over-collapse)."""
    api.send_order(*_OPEN_ARGS, timeout=0.15, intent_id="intent-A", **_OPEN_KW)
    api.send_order(*_OPEN_ARGS, timeout=0.15, intent_id="intent-B", **_OPEN_KW)
    assert len(_new_order_reqs(session)) == 2


# ── (b) late terminal event must resolve the departed sender ───────────────


def test_late_terminal_fill_resolves_departed_sender(api, session):
    """REPRO (b): the first waiter times out (indeterminate) and departs;
    the ORDER_FILLED event arrives AFTER the wait expired. The terminal
    verdict (fill + position_id + price) must be recorded on the intent,
    the on_order_filled relay must fire exactly once, and a retried
    same-id call must return the RESOLVED verdict — with no second wire
    request."""
    FILLED = ProtoOAExecutionType.Value("ORDER_FILLED")
    fired: list = []
    api.register_order_callback(
        "on_order_filled", lambda ns, p: fired.append((ns, p))
    )

    r1 = api.send_order(*_OPEN_ARGS, timeout=0.15, intent_id="intent-fill-1",
                        **_OPEN_KW)
    assert r1["status"] == "submitted"  # first waiter departed indeterminate

    # Late terminal event — correlated by the ONE routed request's coid.
    reqs = _new_order_reqs(session)
    assert len(reqs) == 1
    coid = reqs[0].clientOrderId
    assert coid, "routed request carried no clientOrderId"
    api._handle_execution_payload(
        _exec_payload(coid, FILLED, position_id=777, raw_price=1.58551)
    )

    # Relay: hub fan-out fired exactly once with the real fields.
    assert len(fired) == 1, (
        "late ORDER_FILLED after waiter timeout was DROPPED — sender never "
        "learned the fill (no on_order_filled relay)"
    )
    ns, _ = fired[0]
    assert ns.order_id == coid
    assert ns.position_id == 777
    assert ns.status == "filled"

    # The departed sender's retry (same intent id) collects the verdict.
    r2 = api.send_order(*_OPEN_ARGS, timeout=5.0, intent_id="intent-fill-1",
                        **_OPEN_KW)
    assert len(_new_order_reqs(session)) == 1, "retry routed a duplicate"
    assert r2["status"] == "filled"
    assert r2["position_id"] == 777
    assert r2["filled_price"] == pytest.approx(1.58551)
    assert r2["order_id"] == coid


def test_late_terminal_reject_resolves_departed_sender(api, session):
    """REPRO (b) reject arm: a late ORDER_ERROR_EVENT (2132) after the
    waiter departed must record the rejected verdict (errorCode+description
    reason), fire the on_order_rejected relay exactly once, and a retried
    same-id call returns the rejected verdict without a second wire
    request."""
    fired: list = []
    api.register_order_callback(
        "on_order_rejected", lambda ns, p: fired.append((ns, p))
    )

    r1 = api.send_order(*_OPEN_ARGS, timeout=0.15, intent_id="intent-rej-1",
                        **_OPEN_KW)
    assert r1["status"] == "submitted"

    coid = _new_order_reqs(session)[0].clientOrderId
    error_payload = SimpleNamespace(
        orderId=900002, positionId=0,
        errorCode="TRADING_BAD_STOPS", description="New SL for SELL...",
    )
    api._handle_order_error_payload(error_payload)

    assert len(fired) == 1, (
        "late ORDER_ERROR after waiter timeout was DROPPED — sender never "
        "learned the rejection"
    )
    ns, _ = fired[0]
    assert ns.order_id == coid
    assert ns.status == "rejected"
    assert "TRADING_BAD_STOPS" in ns.reason

    r2 = api.send_order(*_OPEN_ARGS, timeout=5.0, intent_id="intent-rej-1",
                        **_OPEN_KW)
    assert len(_new_order_reqs(session)) == 1, "retry routed a duplicate"
    assert r2["status"] == "rejected"
    assert r2["accepted"] is False
    assert "TRADING_BAD_STOPS" in r2["reason"]
    assert r2["order_id"] == coid


def test_close_retry_same_intent_routes_no_duplicate_close(api, session):
    """REPRO (a)+(b) close arm: close retried with the same intent id must
    route exactly ONE ProtoOAClosePositionReq (T0: closes routed twice
    6min apart), and the late close fill (positionId-only event) must
    resolve the retry with the filled verdict + position_id."""
    FILLED = ProtoOAExecutionType.Value("ORDER_FILLED")

    r1 = api.close_position(777, 0.01, timeout=0.15, intent_id="intent-close-1")
    assert r1["status"] == "submitted"
    assert r1["order_id"] == "close-777"
    assert len(_close_reqs(session)) == 1
    assert len([r for r, _ in session.sent
                if isinstance(r, ProtoOAReconcileReq)]) == 1

    # Late terminal close event (no clientOrderId echo — positionId only).
    api._handle_execution_payload(
        _close_exec_payload(FILLED, position_id=777, raw_price=1.58551)
    )

    # Retry: same close intent — no second close request, no second
    # reconcile; the recorded verdict (with position_id) comes back.
    r2 = api.close_position(777, 0.01, timeout=5.0, intent_id="intent-close-1")
    assert len(_close_reqs(session)) == 1, (
        "close retry routed a DUPLICATE ProtoOAClosePositionReq"
    )
    assert len([r for r, _ in session.sent
                if isinstance(r, ProtoOAReconcileReq)]) == 1, (
        "close retry ran a redundant reconcile round-trip"
    )
    assert r2["status"] == "filled"
    assert r2["position_id"] == 777
    assert r2["filled_price"] == pytest.approx(1.58551)
    assert r2["order_id"] == "close-777"


# ── (c) SIGTERM groundwork: shutdown resolves pending waiters ──────────────


def test_shutdown_resolves_pending_waiters_clean(api, session):
    """AC3 groundwork: in-flight open + close waiters must wake PROMPTLY
    when shutdown sweeps the API (SIGTERM teardown) — each with an explicit
    indeterminate-shutdown verdict (never a fabricated fill), and the
    pending maps must come back empty."""
    open_holder: dict = {}
    close_holder: dict = {}

    def run_open() -> None:
        open_holder["res"] = api.send_order(
            *_OPEN_ARGS, timeout=25.0, intent_id="intent-term-1", **_OPEN_KW)

    def run_close() -> None:
        close_holder["res"] = api.close_position(
            777, 0.01, timeout=25.0, intent_id="intent-term-close")

    t_open = threading.Thread(target=run_open)
    t_close = threading.Thread(target=run_close)
    t_open.start()
    t_close.start()
    deadline = time.time() + 2
    while time.time() < deadline and not (api._pending and api._pending_closes):
        time.sleep(0.005)
    assert api._pending, "open waiter never registered"
    assert api._pending_closes, "close waiter never registered"

    api.shutdown()  # the SIGTERM teardown hook
    t_open.join(5)
    t_close.join(5)
    assert not t_open.is_alive(), "shutdown did not wake the open waiter"
    assert not t_close.is_alive(), "shutdown did not wake the close waiter"

    res_o = open_holder["res"]
    res_c = close_holder["res"]
    for res in (res_o, res_c):
        assert res["status"] == "submitted"
        assert res["reason"] == "indeterminate_shutdown"
    assert res_o["order_id"].startswith("bk-")
    assert res_c["order_id"] == "close-777"
    assert api._pending == {} and api._pending_closes == {}, (
        "shutdown must clear the pending maps"
    )
    # Shutdown must not have routed anything new.
    assert len(_new_order_reqs(session)) == 1
    assert len(_close_reqs(session)) == 1
