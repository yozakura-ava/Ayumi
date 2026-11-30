"""Regression coverage for clientOrderId-less terminal correlation."""
import threading
import time
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed
from adapters.ctrader.broker_order_state import SessionOrderApi
from ctrader_broker.errors import BrokerBadRequestError
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAExecutionType


class FakeSession:
    def register_message_handler(self, *_args):
        return None


def _api():
    return SessionOrderApi(FakeSession(), 1)


def _entry(client_id):
    return {
        "event": Event(),
        "result": None,
        "accepted": False,
        "_client_order_id": client_id,
    }


def test_tick_callback_does_not_block_reader_during_order_wait():
    """A blocking strategy callback must not stall later IPC ticks."""
    feed = BrokerSpotFeed(["EURUSD", "GBPUSD"])
    started = Event()
    release = Event()
    seen = []

    def callback(tick):
        seen.append(tick.bid)
        started.set()
        release.wait(5)

    feed.on_tick(callback)

    def reader():
        feed._on_event("tick", {"symbol": "EURUSD", "bid": 1.1, "ask": 1.2})
        feed._on_event("tick", {"symbol": "GBPUSD", "bid": 1.2, "ask": 1.3})

    t = Thread(target=reader)
    t.start()
    assert started.wait(1)
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and len(seen) < 2:
        time.sleep(0.01)
    assert len(seen) >= 2, "reader stalled behind a blocking strategy callback"
    release.set()
    t.join(2)
    feed.close()


def test_same_symbol_ticks_remain_ordered_across_other_symbol_block():
    feed = BrokerSpotFeed(["EURUSD", "GBPUSD"])
    release = Event()
    seen = []

    def callback(tick):
        seen.append((tick.symbol_id, tick.bid))
        if tick.symbol_id == feed.resolve_symbol_id("GBPUSD"):
            release.wait(5)

    feed.on_tick(callback)
    feed._on_event("tick", {"symbol": "GBPUSD", "bid": 2.0, "ask": 2.1})
    feed._on_event("tick", {"symbol": "EURUSD", "bid": 1.0, "ask": 1.1})
    feed._on_event("tick", {"symbol": "EURUSD", "bid": 1.5, "ask": 1.6})
    deadline = time.time() + 1
    while time.time() < deadline and len(seen) < 3:
        time.sleep(0.01)
    assert [bid for sid, bid in seen if sid == feed.resolve_symbol_id("EURUSD")] == [1.0, 1.5]
    release.set()
    feed.close()


def test_new_order_submit_and_wait_run_off_tick_shard():
    feed = BrokerSpotFeed(["EURUSD"], order_timeout_s=1.0)
    submitted = Event()
    release = Event()

    class BlockingClient:
        def send_order(self, _params, timeout_s):
            submitted.set()
            release.wait(2)
            return {"order_id": "wire-async", "accepted": True}

    feed._client = BlockingClient()
    feed._running = True
    started_at = time.monotonic()
    order = feed.new_order(10001, 1, 1000, sl=1.0)
    assert time.monotonic() - started_at < 0.2
    assert order.status.value == "pending"
    assert submitted.wait(1)
    release.set()
    feed.close()


def test_stop_start_reuses_feed_executors_and_new_client():
    clients = []

    class RestartClient:
        def __init__(self, **_kwargs):
            self.submitted = Event()
            self.closed = False
            clients.append(self)

        def subscribe(self, _channels, _symbols):
            return None

        def send_order(self, _params, timeout_s):
            self.submitted.set()
            return {"order_id": "wire-restart", "accepted": True}

        def close(self):
            self.closed = True

    feed = BrokerSpotFeed(
        ["EURUSD"], client_factory=RestartClient, order_timeout_s=0.05,
    )
    assert feed.start(["EURUSD"])
    feed.stop()
    assert clients[0].closed
    assert feed.start(["EURUSD"])
    order = feed.new_order(10001, 1, 1000, sl=1.0)
    assert clients[1].submitted.wait(1)
    assert order.order_id == "wire-restart"
    feed.close()


def test_queued_submit_after_disconnect_reconnect_is_stale_without_wire_call():
    started = Event()
    release = Event()
    started_count = 0
    count_lock = threading.Lock()

    def occupy_worker():
        nonlocal started_count
        with count_lock:
            started_count += 1
            if started_count == 4:
                started.set()
        release.wait(2)

    class CountingClient:
        def __init__(self):
            self.calls = 0

        def send_order(self, _params, timeout_s):
            self.calls += 1
            return {"order_id": "must-not-send", "accepted": True}

        def close(self):
            return None

    client = CountingClient()
    feed = BrokerSpotFeed(["EURUSD"], order_timeout_s=0.05)
    feed._client = client
    feed._running = True
    blockers = [feed._order_submitter.submit(occupy_worker) for _ in range(4)]
    assert started.wait(1)

    order = feed.new_order(10001, 1, 1000, sl=1.0)
    feed._on_disconnect("synthetic")
    feed._on_reconnect({"client_id": "reconnected"})
    release.set()
    deadline = time.monotonic() + 1.0
    while order.status.value != "rejected" and time.monotonic() < deadline:
        time.sleep(0.001)
    assert order.status.value == "rejected"
    assert order.reason == "stale_submission_epoch"
    assert client.calls == 0
    for blocker in blockers:
        blocker.result(timeout=1)
    feed.close()


def test_filled_order_never_receives_disconnect_reason():
    feed = BrokerSpotFeed(["EURUSD"])
    order = feed._make_order(
        feed.symbols[10001], "long", "MARKET", 1000, None, 1.0, None, "",
    )
    event = Event()
    feed._pending["wire-filled"] = (order, event)
    feed._dispatch_order_event({"order_id": "wire-filled", "kind": "filled"})
    feed._on_disconnect("late disconnect")
    assert order.status.value == "filled"
    assert "broker_disconnected" not in (getattr(order, "reason", "") or "")
    feed.close()


def test_tick_backpressure_warns_and_capacity_recovers(caplog):
    feed = BrokerSpotFeed(["EURUSD"])
    release = Event()
    started = Event()
    seen = []

    def callback(tick):
        seen.append(tick.bid)
        if len(seen) == 1:
            started.set()
            release.wait(2)

    feed.on_tick(callback)
    for index in range(40):
        feed._on_event(
            "tick",
            {"symbol": "EURUSD", "bid": 1.1 + index, "ask": 1.2 + index},
        )
    assert started.wait(1)
    assert any("dropping tick under callback backpressure" in record.message
               for record in caplog.records)

    release.set()
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and len(seen) < 32:
        time.sleep(0.01)
    assert len(seen) == 32

    feed._on_event("tick", {"symbol": "EURUSD", "bid": 9.1, "ask": 9.2})
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and len(seen) < 33:
        time.sleep(0.01)
    assert len(seen) == 33
    feed.close()


def test_clientless_filled_event_resolves_sole_pending_order():
    api = _api()
    entry = _entry("bk-123")
    api._pending["bk-123"] = entry
    payload = SimpleNamespace(
        order=SimpleNamespace(clientOrderId="", orderId=0, positionId=0),
        position=SimpleNamespace(positionId=7, price=1.1),
        deal=SimpleNamespace(executionPrice=0),
        executionType=ProtoOAExecutionType.Value("ORDER_FILLED"),
        errorCode="",
        description="",
    )
    api._handle_execution_payload(payload)
    assert entry["result"]["status"] == "filled"
    assert entry["result"]["order_id"] == "bk-123"
    assert entry["event"].is_set()


def test_clientless_filled_event_callback_preserves_client_order_id():
    """Fallback correlation must keep the routed clientOrderId.

    The cTrader event may contain only its numeric wire orderId. Returning
    that value from SessionOrderApi made SessionOwner emit an event for a
    FeedHub route registered under bk-*, so the fill was dropped before
    reaching the submitting client.
    """
    api = _api()
    entry = _entry("bk-routed")
    api._pending["bk-routed"] = entry
    callbacks = []
    api.register_order_callback(
        "on_order_filled", lambda order, _payload: callbacks.append(order)
    )
    payload = SimpleNamespace(
        order=SimpleNamespace(clientOrderId="", orderId=9001, positionId=0),
        position=SimpleNamespace(positionId=7, price=1.1),
        deal=SimpleNamespace(executionPrice=0),
        executionType=ProtoOAExecutionType.Value("ORDER_FILLED"),
        errorCode="",
        description="",
    )

    api._handle_execution_payload(payload)

    assert entry["result"]["order_id"] == "bk-routed"
    assert callbacks and callbacks[0].order_id == "bk-routed"


def test_order_error_callback_preserves_client_order_id():
    """ORDER_ERROR terminal events must route callbacks by clientOrderId.

    Mirrors the ORDER_FILLED pattern above: a ProtoOAOrderErrorEvent
    carries only its numeric wire orderId, so the verdict namespace must
    expose the pending entry's original _client_order_id — the FeedHub
    route key — or the submitting client never sees the rejection.
    """
    api = _api()
    entry = _entry("bk-err-routed")
    api._pending["bk-err-routed"] = entry
    callbacks = []
    api.register_order_callback(
        "on_order_rejected", lambda order, _payload: callbacks.append(order)
    )
    payload = SimpleNamespace(
        orderId=9002, positionId=0,
        errorCode="TRADING_BAD_STOPS", description="invalid stop",
    )

    api._handle_order_error_payload(payload, payload_type=2132)

    assert entry["result"]["order_id"] == "bk-err-routed"
    assert callbacks and callbacks[0].order_id == "bk-err-routed"
    assert callbacks[0].status == "rejected"


def test_open_order_rejected_callback_preserves_client_order_id():
    """Open-order ORDER_REJECTED events must keep the clientOrderId route.

    A cTrader execution event with executionType ORDER_REJECTED and a
    populated order.clientOrderId must resolve the pending entry and emit
    on_order_rejected with the original generated client order id — the
    id the submitting client registered its route under.
    """
    api = _api()
    entry = _entry("bk-rej-routed")
    api._pending["bk-rej-routed"] = entry
    callbacks = []
    api.register_order_callback(
        "on_order_rejected", lambda order, _payload: callbacks.append(order)
    )
    payload = SimpleNamespace(
        order=SimpleNamespace(clientOrderId="bk-rej-routed", orderId=9003,
                              positionId=0),
        position=SimpleNamespace(positionId=0, price=0),
        deal=SimpleNamespace(executionPrice=0),
        executionType=ProtoOAExecutionType.Value("ORDER_REJECTED"),
        errorCode="TRADING_BAD_VOLUME", description="invalid volume",
    )

    api._handle_execution_payload(payload)

    assert entry["result"]["order_id"] == "bk-rej-routed"
    assert callbacks and callbacks[0].order_id == "bk-rej-routed"
    assert callbacks[0].status == "rejected"
    assert "TRADING_BAD_VOLUME" in callbacks[0].reason


def test_order_event_resolves_pending_after_indeterminate_reply():
    """A late order-channel terminal event supersedes a pending reply."""
    feed = BrokerSpotFeed(["EURUSD"])
    order = feed._make_order(
        feed.symbols[10001], "long", "MARKET", 1000, None, 1.0, None, "",
    )
    order.reason = "indeterminate_no_execution_event"
    event = Event()
    feed._pending["bk-late-fill"] = (order, event)

    feed._dispatch_order_event({
        "channel": "order",
        "order_id": "bk-late-fill",
        "clientOrderId": "bk-late-fill",
        "kind": "filled",
        "status": "filled",
        "position_id": 123,
        "filled_price": 1.1,
    })

    assert order.status.value == "filled"
    assert order.position_id == 123
    assert event.is_set()
    feed.close()


def test_order_id_only_error_resolves_rejection_reason():
    api = _api()
    entry = _entry("bk-456")
    api._pending["bk-456"] = entry
    payload = SimpleNamespace(
        orderId=9001, positionId=0, errorCode="TRADING_BAD_STOPS",
        description="invalid stop",
    )
    api._handle_order_error_payload(payload)
    assert entry["result"]["status"] == "rejected"
    assert "TRADING_BAD_STOPS" in entry["result"]["reason"]


def test_clientless_fallback_is_fail_closed_with_two_pending_orders():
    api = _api()
    first, second = _entry("bk-a"), _entry("bk-b")
    api._pending.update({"bk-a": first, "bk-b": second})
    payload = SimpleNamespace(
        order=SimpleNamespace(clientOrderId="", orderId=0, positionId=0),
        position=SimpleNamespace(positionId=0, price=0),
        deal=SimpleNamespace(executionPrice=0),
        executionType=ProtoOAExecutionType.Value("ORDER_FILLED"),
        errorCode="", description="",
    )
    api._handle_execution_payload(payload)
    assert first["result"] is None
    assert second["result"] is None
    assert not first["event"].is_set()
    assert not second["event"].is_set()


def test_real_empty_order_error_resolves_rejected_verdict():
    """A real ProtoOAOrderErrorEvent has no usable order identifiers."""
    api = _api()
    entry = _entry("bk-real-shape")
    api._pending["bk-real-shape"] = entry
    payload = SimpleNamespace(
        orderId=0, clientOrderId=None, positionId=0,
        errorCode="INVALID_REQUEST", description="invalid price precision",
    )
    api._handle_order_error_payload(payload, payload_type=2132)
    assert entry["result"] == {
        "order_id": "bk-real-shape", "status": "rejected", "accepted": False,
        "position_id": None, "filled_price": None,
        "reason": "INVALID_REQUEST: invalid price precision",
    }
    assert entry["event"].is_set()

def test_clientless_order_error_is_fail_closed_with_two_pending_orders():
    api = _api()
    first, second = _entry("bk-error-a"), _entry("bk-error-b")
    api._pending.update({"bk-error-a": first, "bk-error-b": second})
    payload = SimpleNamespace(
        orderId=0, clientOrderId=None, positionId=0,
        errorCode="INVALID_REQUEST", description="invalid price precision",
    )
    api._handle_order_error_payload(payload, payload_type=2132)
    assert first["result"] is None
    assert second["result"] is None
    assert not first["event"].is_set()
    assert not second["event"].is_set()


def test_wire_prices_round_to_cached_symbol_digits():
    class CaptureSession(FakeSession):
        def __init__(self):
            self.sent = []

        def send(self, request, *_args, **_kwargs):
            self.sent.append(request)
            return None

    session = CaptureSession()
    api = SessionOrderApi(session, 1)
    api._symbol_ids = {"USDJPY": 5}
    api._symbol_lots = {"USDJPY": 100_000}
    api._symbol_digits = {"USDJPY": 3}
    api.send_order(
        "USDJPY", "sell", "limit", 0.01, price=158.9875,
        sl=159.08750000000002, tp=158.88750000000002, timeout=0.001,
    )
    req = session.sent[-1]
    assert req.limitPrice == 158.988
    assert req.stopLoss == 159.088
    assert req.takeProfit == 158.888


def test_prepopulated_id_without_digits_fails_closed_before_wire_send():
    class CaptureSession(FakeSession):
        def __init__(self):
            self.sent = []

        def send(self, request, *_args, **_kwargs):
            self.sent.append(request)
            return None

    session = CaptureSession()
    api = SessionOrderApi(session, 1)
    api._symbol_ids = {"USDJPY": 5}
    api._symbol_lots = {"USDJPY": 100_000}
    with pytest.raises(BrokerBadRequestError, match="precision unresolved"):
        api.send_order(
            "USDJPY", "sell", "limit", 0.01, price=158.9875,
            sl=159.0875, tp=158.8875, timeout=0.001,
        )
    assert session.sent == []


class _OrderClient:
    def __init__(self):
        self._next = 1

    def send_order(self, _params, timeout_s):
        order_id = f"wire-{self._next}"
        self._next += 1
        return {"order_id": order_id, "accepted": True}


def test_same_intent_timeout_escalates_at_three_and_resolved_wait_resets(caplog, monkeypatch):
    # Card 751c5268: suite-order determinism. Prior tests may leave the
    # 'ayumi.broker.*' logger at a raised level or with propagation off,
    # so the escalation record only surfaced during teardown capture.
    # Pin the level explicitly and give the background timeout bookkeeping
    # a generous CI-jitter bound (10s) instead of a 1s race; the escalation
    # is logged synchronously from _dispatch_order_event, so a generous
    # poll makes it observable in the assertion phase.
    #
    # PR #19 CI follow-up: caplog captures via a handler on the ROOT logger,
    # so ANY earlier test that strips root handlers (BlendForwardTestRunner
    # / ForwardTestEngine construction calls setup_logging, which removes
    # every root handler — including caplog's) or otherwise breaks the
    # capture path silences caplog regardless of level. Attach caplog's own
    # handler directly to the target logger (try/finally removal) and force
    # propagate=True for the test duration, so capture is independent of
    # root-logger state. Assertions unchanged.
    import logging

    _target = logging.getLogger("ayumi.broker.broker_feed_adapter")
    monkeypatch.setattr(_target, "propagate", True)
    monkeypatch.setattr(_target, "level", logging.ERROR)
    _target.addHandler(caplog.handler)
    try:
        feed = BrokerSpotFeed(["EURUSD"], order_timeout_s=0.001)
        feed._client = _OrderClient()

        for _ in range(3):
            feed.new_order(10001, 1, 1000, sl=1.0, intent_id="sig-repeat")

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if feed._intent_timeout_counts.get("sig-repeat") == 3:
                break
            time.sleep(0.001)
        assert feed._intent_timeout_counts.get("sig-repeat") == 3
        # Load-flake hardening (r10 review coverage note, card dd033487):
        # under heavy load pytest's log capture has emitted this record more
        # than once. The behavioral fact under test is that escalation fired
        # and is visible in the captured log; the exact record count is a
        # log-capture artifact, so assert presence, not a fragile == 1 count.
        escalation_records = [
            record for record in caplog.records if "escalation" in record.message
        ]
        assert escalation_records, "expected at least one timeout escalation record"
        assert sum("escalation" in record.message for record in caplog.records) >= 1
    finally:
        _target.removeHandler(caplog.handler)

    result = {}

    def submit():
        result["order"] = feed.new_order(
            10001, 1, 1000, sl=1.0, timeout=1.0, intent_id="sig-repeat",
        )

    worker = Thread(target=submit)
    worker.start()
    order_id = "wire-4"
    for _ in range(100):
        if order_id in feed._pending:
            break
        time.sleep(0.001)
    feed._dispatch_order_event({"order_id": order_id, "kind": "filled"})
    worker.join(timeout=1)

    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and result["order"].status.value != "filled":
        time.sleep(0.001)
    assert result["order"].status.value == "filled"
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and "sig-repeat" in feed._intent_timeout_counts:
        time.sleep(0.001)
    assert "sig-repeat" not in feed._intent_timeout_counts
    feed.close()


def _late_fill_engine(feed):
    """Build the smallest engine state needed for the real late-fill hook."""
    from adapters.ctrader.forward_test_engine import ForwardTestEngine

    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._market_feed = feed
    engine._lock = threading.RLock()
    engine._pending_outcome_keys = set()
    engine._live_fill_count = 0
    engine._health = SimpleNamespace(
        live_fills=0,
        signals_traded=0,
        signals_pending=1,
        signals_failed_live=0,
        rejection_breakdown={},
        last_rejection_errorcode="",
    )
    engine._correlation_gate = None
    engine._blend_runner = None
    engine._register_blend_position_mapping = lambda *_args: None
    return engine


def _late_fill_signal():
    return SimpleNamespace(
        symbol="EURUSD",
        direction=SimpleNamespace(value="long"),
        stop_loss=None,
        take_profit_1=None,
    )


@pytest.mark.parametrize("fill_before_registration", [True, False])
def test_order_scoped_callback_reconciles_terminal_event_in_either_order(
    fill_before_registration,
):
    """Atomic adapter registration handles both sides of the event race."""
    feed = BrokerSpotFeed(["EURUSD"], order_timeout_s=1.0)
    feed._running = True
    order = feed._make_order(
        feed.symbols[10001], "long", "MARKET", 1000, None, 1.0, None, "",
    )
    feed._pending["wire-race"] = (order, Event())
    engine = _late_fill_engine(feed)

    fill = {
        "order_id": "wire-race",
        "kind": "filled",
        "status": "filled",
        "position_id": 305917252,
    }
    if fill_before_registration:
        feed._dispatch_order_event(fill)
        engine._register_late_fill_callbacks(order, _late_fill_signal(), "s1")
    else:
        engine._register_late_fill_callbacks(order, _late_fill_signal(), "s1")
        feed._dispatch_order_event(fill)

    deadline = time.monotonic() + 1
    while engine._health.live_fills != 1 and time.monotonic() < deadline:
        time.sleep(0.001)

    assert order.status.value == "filled"
    assert engine._health.live_fills == 1
    assert engine._health.signals_traded == 1
    assert engine._health.signals_pending == 0
    assert engine._pending_outcome_keys == set()

    # A duplicate terminal event cannot replay the order-scoped callback.
    feed._dispatch_order_event(fill)
    assert engine._health.live_fills == 1
    feed.close()


def test_async_pending_order_rekeys_then_late_fill_runs_engine_callback(caplog):
    """Callbacks registered while order_id is empty survive the broker re-key."""
    caplog.set_level("INFO")
    reply = Event()
    reply_started = Event()

    class DelayedReplyClient:
        def send_order(self, _params, timeout_s):
            reply_started.set()
            assert reply.wait(timeout_s)
            return {"order_id": "wire-late", "accepted": True}

        def close(self):
            return None

    feed = BrokerSpotFeed(["EURUSD"], order_timeout_s=1.0)
    feed._client = DelayedReplyClient()
    feed._running = True
    engine = _late_fill_engine(feed)
    order = feed.new_order(10001, 1, 1000, sl=1.0)
    engine._register_late_fill_callbacks(order, _late_fill_signal(), "s1")
    assert order.order_id == ""
    assert reply_started.wait(1)

    reply.set()
    deadline = time.monotonic() + 1
    while order.order_id != "wire-late" and time.monotonic() < deadline:
        time.sleep(0.001)
    assert order.order_id == "wire-late"
    feed._dispatch_order_event({
        "order_id": "wire-late",
        "kind": "filled",
        "status": "filled",
        "position_id": 305917250,
        "filled_price": 1.1,
    })

    deadline = time.monotonic() + 1
    while engine._health.live_fills != 1 and time.monotonic() < deadline:
        time.sleep(0.001)
    assert order.status.value == "filled"
    assert engine._live_fill_count == 1
    assert engine._health.signals_traded == 1
    assert engine._health.signals_pending == 0
    assert any("order event applied: order_id=wire-late status=filled position_id=305917250" in record.message for record in caplog.records)
    feed.close()


def test_fill_before_reply_is_applied_after_rekey_and_runs_callback():
    """An early event is retained and emitted when the reply assigns its id."""
    reply = Event()
    reply_started = Event()

    class DelayedReplyClient:
        def send_order(self, _params, timeout_s):
            reply_started.set()
            assert reply.wait(timeout_s)
            return {"order_id": "wire-early", "accepted": True}

        def close(self):
            return None

    feed = BrokerSpotFeed(["EURUSD"], order_timeout_s=1.0)
    feed._client = DelayedReplyClient()
    feed._running = True
    engine = _late_fill_engine(feed)
    order = feed.new_order(10001, 1, 1000, sl=1.0)
    engine._register_late_fill_callbacks(order, _late_fill_signal(), "s1")
    assert order.order_id == ""
    assert reply_started.wait(1)

    feed._dispatch_order_event({
        "order_id": "wire-early",
        "kind": "filled",
        "status": "filled",
        "position_id": 305917251,
    })
    assert order.status.value == "pending"
    reply.set()

    deadline = time.monotonic() + 1
    while engine._health.live_fills != 1 and time.monotonic() < deadline:
        time.sleep(0.001)
    assert order.order_id == "wire-early"
    assert order.status.value == "filled"
    assert engine._live_fill_count == 1
    assert engine._health.signals_traded == 1
    feed.close()
