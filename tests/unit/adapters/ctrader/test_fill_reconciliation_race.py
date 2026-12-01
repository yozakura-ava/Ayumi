"""Card 05b0d356 — roster fill-reconciliation race regression tests.

T0 journal signature (2026-11-25 00:30:03Z, journalctl T0):
  * two content-identical roster dispatches collapsed onto ONE wire order
    (bk-37593ea2845a → position 306092628) by the af0b0301 intent registry
    (service log: "intent sig-d9b258590535 claimed concurrently");
  * the fill applied sub-second (broker round-trip recv 00:30:02.394 →
    execType=3 terminal 00:30:03.522; IPC replies fc-2/fc-4/fc-3 written
    00:30:03.823) — BOTH dispatch waiters received the SAME verdict dict;
  * the second registration displaced the first (order, event) pair keyed
    under the shared wire order id, the single hub order event resolved
    only the keyed pair, and the displaced waiter's 30s window expired at
    00:30:33Z → a false 'indeterminate' stamp on an order whose wire twin
    FILLED 30 seconds earlier;
  * the engine's late-callback path labeled the sub-second fill 'Late'
    with no latency measurement (new_order is non-blocking, so EVERY fill
    resolves through the callback seam and the pre-fix label misfired on
    all of them).

BOTH-WAY contract pinned here:
  * an already-applied FILLED verdict beats a stale tracker timeout
    (FILLED, no indeterminate reason, on_order_filled fired exactly once);
  * a genuinely unapplied timeout still downgrades to indeterminate
    (real stalls are never masked);
  * the 'Late fill' label fires only on real measured latency over the
    threshold — a sub-second callback-resolved fill is on-time;
  * the placeholder→wire-oid re-key replay resolves the SAME (order,
    event) pair exactly once (no split-brain).

Fake-IPC only: no sockets, no broker service, no cTrader stack (same
harness shape as tests/unit/adapters/ctrader/test_broker_feed_glue.py).
"""

from __future__ import annotations

import logging
import re
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from adapters.ctrader.broker_feed_adapter import (
    _INDETERMINATE_REASON,
    BrokerSpotFeed,
)
from adapters.ctrader.forward_test_engine import ForwardTestEngine
from adapters.ctrader.models import (
    CTraderTradeSignal,
    OrderStatus,
    TradeDirection,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOATradeSide

RACE_ORDER_ID = "bk-37593ea2845a"
RACE_POSITION_ID = 306092628
RACE_FILLED_PRICE = 1.09593


class FakeFeedClient:
    """Fake BrokerFeedClient: records subscribe/send_order, replays events.

    ``shared_order_id`` models the af0b0301 registry verdict shape: every
    duplicate dispatch of the same intent receives the SAME order_id back
    from send_order (one wire order, one verdict, N waiters).
    """

    def __init__(self, *args, shared_order_id=None, deliver_before_reply=False,
                 **kwargs):
        self.kwargs = dict(kwargs)
        self.subscribed = None
        self.sent: list[dict] = []
        self.client_id = 75  # cid of the T0 roster feed client
        self._shared_order_id = shared_order_id
        self._deliver_before_reply = deliver_before_reply

    def subscribe(self, channels, symbols=None):
        self.subscribed = (list(channels), list(symbols or []))
        return {"client_id": self.client_id, "channels": channels}

    def send_order(self, params, *, timeout_s=None):
        self.sent.append(dict(params))
        oid = self._shared_order_id or f"ord-{len(self.sent)}"
        if self._deliver_before_reply:
            # Re-key race (checklist edge 2): the hub's order event frame
            # beats the IPC reply frame on the wire — the fill parks in
            # _early under the wire oid BEFORE the submit reply re-keys
            # _pending. Synchronous on the submit task's thread: same
            # lock discipline, same code path as the reader thread.
            self.kwargs["on_event"]("order", {
                "order_id": oid, "kind": "filled",
                "position_id": RACE_POSITION_ID,
                "filled_price": RACE_FILLED_PRICE,
            })
        return {"order_id": oid, "status": "submitted", "accepted": True}

    def close(self):
        pass


def make_feed(client_kwargs=None, **kw):
    client = FakeFeedClient(**(client_kwargs or {}))

    def factory(**fkw):
        client.kwargs.update(fkw)
        return client

    feed = BrokerSpotFeed(["EURUSD", "XAUUSD"], lot_size=100_000,
                          client_factory=factory, **kw)
    return feed, client


def _wait_terminal(orders, timeout=5.0):
    """Poll until every order reached a terminal status (or deadline)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(o.status in (OrderStatus.FILLED, OrderStatus.REJECTED,
                            OrderStatus.CANCELLED) for o in orders):
            return True
        time.sleep(0.005)
    return all(o.status in (OrderStatus.FILLED, OrderStatus.REJECTED,
                            OrderStatus.CANCELLED) for o in orders)


def _make_signal() -> CTraderTradeSignal:
    return CTraderTradeSignal(
        symbol="EURUSD",
        direction=TradeDirection.SHORT,
        entry_price=1.09593,
        stop_loss=1.09693,
        take_profit_1=1.09493,
        take_profit_2=None,
        take_profit_3=None,
        volume=0.5,
        confidence=0.57,
        rationale="fill_reconciliation_race_test",
        timestamp=None,
        strategy_id="dc-rsi-m5-eurusd-rnd2026111722-01",
    )


def _engine_for_late_path(feed, threshold_s: float):
    """Minimal engine (init bypassed) driving the REAL _release_late closure.

    The late-callback registration goes through the REAL feed
    (register_order_callbacks_atomic), so the captured closure is exactly
    the production seam; _blend_runner is a recording double.
    """
    with patch.object(ForwardTestEngine, "__init__", return_value=None):
        engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._lock = MagicMock()
    engine._pending_outcome_keys = set()
    engine._live_fill_count = 0
    engine._health = MagicMock()
    engine._health.live_fills = 0
    engine._health.signals_traded = 0
    engine._health.signals_pending = 1
    engine._health.signals_failed_live = 0
    engine._correlation_gate = None
    engine._demo_judge = None
    engine._trade_logger = None
    engine._config = SimpleNamespace(late_fill_threshold_s=threshold_s)
    blend_runner = MagicMock()
    engine._blend_runner = blend_runner
    engine._market_feed = feed
    return engine, blend_runner


# ── (i) applied-fill-beats-timeout (the 00:30:03→00:30:33 journal shape) ──

def test_applied_fill_beats_timeout_duplicate_dispatch():
    """RED-SIDE on pre-fix code: two dispatches of one intent share the
    wire order id; the single order event resolves the keyed pair and the
    displaced waiter's short window expires anyway — the applied FILLED
    verdict must win: both orders FILLED, NO indeterminate reason, and
    on_order_filled fired exactly ONCE for the wire order."""
    feed, client = make_feed(
        {"shared_order_id": RACE_ORDER_ID}, order_timeout_s=0.15,
    )
    feed.start()
    fills: list[str] = []
    feed.register_callback(
        "on_order_filled", lambda order, data: fills.append(order.order_id)
    )
    sid = feed.name_to_id["EURUSD"]

    order_a = feed.new_order(sid, ProtoOATradeSide.SELL, 50_000,
                             sl=1.09693, tp=1.09493)
    order_b = feed.new_order(sid, ProtoOATradeSide.SELL, 50_000,
                             sl=1.09693, tp=1.09493)
    assert len(client.sent) == 2  # both dispatches reached the broker seam

    # The single hub order event (one wire order → one fill), delivered
    # while BOTH waiters are inside their wait window.
    threading.Timer(0.05, lambda: client.kwargs["on_event"]("order", {
        "order_id": RACE_ORDER_ID, "kind": "filled",
        "position_id": RACE_POSITION_ID, "filled_price": RACE_FILLED_PRICE,
    })).start()

    assert _wait_terminal([order_a, order_b]), "both dispatches must resolve"
    for order in (order_a, order_b):
        assert order.status == OrderStatus.FILLED
        assert getattr(order, "reason", None) != _INDETERMINATE_REASON
        assert order.position_id == RACE_POSITION_ID
        assert order.filled_price == RACE_FILLED_PRICE
    # Exactly-once: the wire event emitted ONE on_order_filled; the
    # reconciliation mirrors state, it never re-emits.
    assert fills == [RACE_ORDER_ID]
    feed.stop()


def test_applied_fill_beats_timeout_same_pair_wait_boundary():
    """The same-pair race: the verdict applies to THIS order while the
    waiter's event object is NOT the one the apply path set (the 00:30:03
    applied / 00:30:33 timed-out shape, forced via short wait_s). The
    post-wait reconciliation must leave FILLED standing — never stamp the
    indeterminate reason on an already-applied verdict."""
    feed, _client = make_feed(order_timeout_s=0.15)
    feed.start()
    sid = feed.name_to_id["EURUSD"]
    order = feed.new_order(sid, ProtoOATradeSide.SELL, 50_000,
                           sl=1.09693, tp=1.09493)
    # The fill verdict applies under the adapter's lock but through a
    # sibling event object (modeling the displaced pair): order.status
    # becomes FILLED while the waiter's own event stays unset.
    sibling_event = threading.Event()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and order.order_id != "ord-1":
        time.sleep(0.005)
    with feed._lock:
        feed._apply_order_event(order, sibling_event, {
            "order_id": order.order_id, "kind": "filled",
            "position_id": RACE_POSITION_ID, "filled_price": RACE_FILLED_PRICE,
        })
    assert order.status == OrderStatus.FILLED

    # The waiter's window still expires (its event was never set) — the
    # stale timed_out flag must NOT downgrade the applied verdict.
    time.sleep(0.25)
    assert order.status == OrderStatus.FILLED
    assert getattr(order, "reason", None) != _INDETERMINATE_REASON
    feed.stop()


# ── (ii) genuine late fill: indeterminate preserved, late label gated ─────

def test_genuine_timeout_still_downgrades_indeterminate():
    """Do NOT mask real stalls: no order event at all within the window →
    the tracker downgrades to indeterminate exactly as before (card
    ce6de98d semantics preserved)."""
    feed, _client = make_feed(order_timeout_s=0.15)
    feed.start()
    sid = feed.name_to_id["EURUSD"]
    order = feed.new_order(sid, ProtoOATradeSide.SELL, 50_000,
                           sl=1.09693, tp=1.09493)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and getattr(order, "reason", None) is None:
        time.sleep(0.005)
    assert order.status == OrderStatus.PENDING
    assert order.reason == _INDETERMINATE_REASON
    feed.stop()


def test_genuine_late_fill_indeterminate_then_late_label(caplog):
    """Full chain (checklist test-plan ii): the fill arrives AFTER the
    timeout window with real latency over the threshold → the adapter
    downgrades to indeterminate first, the late event upgrades the order
    to FILLED (clearing the stale stamp), and the engine's late path
    labels it LATE with the measured latency recorded."""
    feed, client = make_feed(order_timeout_s=0.15)
    feed.start()
    engine, blend_runner = _engine_for_late_path(feed, 0.05)
    signal = _make_signal()
    sid = feed.name_to_id[signal.symbol]

    order = feed.new_order(sid, ProtoOATradeSide.SELL, 50_000,
                           sl=signal.stop_loss, tp=signal.take_profit_1)
    engine._register_late_fill_callbacks(order, signal, signal.strategy_id)

    # 1) Genuine stall: no event inside the window → indeterminate.
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and getattr(order, "reason", None) is None:
        time.sleep(0.005)
    assert order.reason == _INDETERMINATE_REASON
    assert order.status == OrderStatus.PENDING

    # 2) The late fill lands after the window (latency > 0.05s threshold).
    time.sleep(0.05)
    with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
        client.kwargs["on_event"]("order", {
            "order_id": order.order_id, "kind": "filled",
            "position_id": RACE_POSITION_ID, "filled_price": RACE_FILLED_PRICE,
        })
        assert _wait_terminal([order])

    assert order.status == OrderStatus.FILLED
    assert order.reason is None  # the applied fill cleared the stale stamp
    late_lines = [r.getMessage() for r in caplog.records
                  if "Late fill detected" in r.getMessage()]
    assert late_lines, "genuine late fill (latency > threshold) keeps the label"
    assert "fill_latency=" in late_lines[0]
    on_time_lines = [r.getMessage() for r in caplog.records
                     if "Live fill resolved via callback (on-time)" in r.getMessage()]
    assert not on_time_lines
    assert blend_runner.notify_late_fill.called
    feed.stop()


def test_sub_second_callback_fill_is_on_time_no_late_label(caplog):
    """The T0 misfire pinned the other way: a sub-second fill resolved
    through the callback seam (latency well under the threshold) is
    ON-TIME — no 'Late fill' label, latency recorded, and the emission
    seam (notify_late_fill) still fires (it is the fill-row path, not the
    label)."""
    feed, client = make_feed(order_timeout_s=5.0)
    feed.start()
    engine, blend_runner = _engine_for_late_path(feed, 30.0)
    signal = _make_signal()
    sid = feed.name_to_id[signal.symbol]

    order = feed.new_order(sid, ProtoOATradeSide.SELL, 50_000,
                           sl=signal.stop_loss, tp=signal.take_profit_1)
    engine._register_late_fill_callbacks(order, signal, signal.strategy_id)

    with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
        client.kwargs["on_event"]("order", {
            "order_id": order.order_id, "kind": "filled",
            "position_id": RACE_POSITION_ID, "filled_price": RACE_FILLED_PRICE,
        })
        assert _wait_terminal([order])

    assert order.status == OrderStatus.FILLED
    late_lines = [r.getMessage() for r in caplog.records
                  if "Late fill detected" in r.getMessage()]
    assert not late_lines, "sub-second callback fill must NOT be labeled late"
    on_time_lines = [r.getMessage() for r in caplog.records
                     if "Live fill resolved via callback (on-time)" in r.getMessage()]
    assert on_time_lines, "on-time resolution must be logged with the latency"
    assert "fill_latency=" in on_time_lines[0]
    assert blend_runner.notify_late_fill.called  # emission seam intact
    feed.stop()


def test_late_fill_latency_measured_from_dispatch_not_registration(caplog):
    """Rework r1 F1: fill latency is measured from DISPATCH (the clock
    captured before new_order and threaded through registration), not
    from callback registration. This pins the TIMEOUT-path honest
    baseline: registration lags dispatch by the order's full
    event.wait window, and the wire fill lands right after registration
    — true dispatch→fill latency is over the threshold, while a
    registration-time clock would measure ~0 and mislabel the fill
    'on-time' (the exact F1 band: true fills dispatched
    threshold..2*threshold after dispatch logged on-time with
    fill_latency ≈ 0).

    RED-side: pre-fix code has no dispatched_monotonic seam (TypeError)
    — and a clock captured at registration instead of dispatch measures
    ≈ 0 here, losing the 'Late fill detected' label and failing the
    fill_latency pin."""
    feed, client = make_feed(order_timeout_s=0.15)
    feed.start()
    engine, blend_runner = _engine_for_late_path(feed, 0.05)
    signal = _make_signal()
    sid = feed.name_to_id[signal.symbol]

    # Dispatch-site clock — captured BEFORE new_order, exactly like the
    # engine's execute path does post-F1.
    dispatched_monotonic = time.monotonic()
    order = feed.new_order(sid, ProtoOATradeSide.SELL, 50_000,
                           sl=signal.stop_loss, tp=signal.take_profit_1)

    # Let the order's event window genuinely expire (indeterminate
    # stamp): by the time the engine registers late callbacks the
    # registration clock is ~order_timeout_s BEHIND the dispatch clock.
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and getattr(order, "reason", None) is None:
        time.sleep(0.005)
    assert order.reason == _INDETERMINATE_REASON
    assert order.status == OrderStatus.PENDING

    engine._register_late_fill_callbacks(
        order, signal, signal.strategy_id,
        dispatched_monotonic=dispatched_monotonic,
    )

    # The wire fill lands right after registration: true dispatch→fill
    # latency ≈ 0.15s (3x the 0.05s threshold); registration→fill is
    # ~0s — only the threaded dispatch clock measures it honestly.
    with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
        client.kwargs["on_event"]("order", {
            "order_id": order.order_id, "kind": "filled",
            "position_id": RACE_POSITION_ID, "filled_price": RACE_FILLED_PRICE,
        })
        assert _wait_terminal([order])

    assert order.status == OrderStatus.FILLED
    assert order.reason is None  # the applied fill cleared the stale stamp
    # The label is logged AFTER the terminal status on the feed's event
    # thread — poll briefly instead of asserting synchronously (CI timing
    # race; same class as the ipc clients_connected flake).
    late_lines: list[str] = []
    label_deadline = time.monotonic() + 2.0
    while time.monotonic() < label_deadline and not late_lines:
        late_lines = [r.getMessage() for r in caplog.records
                      if "Late fill detected" in r.getMessage()]
        if not late_lines:
            time.sleep(0.01)
    assert late_lines, "true latency over the threshold keeps the late label"
    m = re.search(r"fill_latency=([0-9.]+)s", late_lines[0])
    assert m, f"latency must be recorded: {late_lines[0]!r}"
    measured = float(m.group(1))
    assert measured > 0.05, (
        f"fill_latency must measure dispatch→fill (~0.15s), not "
        f"registration→fill (~0s); got {measured:.3f}s"
    )
    on_time_lines = [r.getMessage() for r in caplog.records
                     if "Live fill resolved via callback (on-time)" in r.getMessage()]
    assert not on_time_lines
    assert blend_runner.notify_late_fill.called  # emission seam intact
    feed.stop()


# ── (iii) re-key replay: single event pair, no split-brain ─────────────────

def test_rekey_replay_resolves_single_event_pair(tmp_path, monkeypatch):
    """A fill event parked in _early under the wire oid (event frame beat
    the submit reply) replays at re-key time to the SAME (order, event)
    pair the waiter awaits: waiter wakes FILLED, exactly one callback, no
    split-brain between the entry the event thread applied to and the
    entry the waiter observes."""
    # Card 751c5268: chdir to tmp_path so any relative-path write (the
    # CI run at ebdc84d0 showed a data/ write from this test under full-
    # suite ordering) lands in the test sandbox; the autouse conftest
    # fixtures restore cwd/env afterwards.
    monkeypatch.chdir(tmp_path)
    feed, client = make_feed(
        {"shared_order_id": "bk-early-1", "deliver_before_reply": True},
        order_timeout_s=1.0,
    )
    feed.start()
    fills: list[str] = []
    feed.register_callback(
        "on_order_filled", lambda order, data: fills.append(order.order_id)
    )
    sid = feed.name_to_id["EURUSD"]

    order = feed.new_order(sid, ProtoOATradeSide.SELL, 50_000,
                           sl=1.09693, tp=1.09493)
    assert _wait_terminal([order])
    assert order.status == OrderStatus.FILLED
    assert order.order_id == "bk-early-1"
    assert order.position_id == RACE_POSITION_ID
    assert order.filled_price == RACE_FILLED_PRICE
    # The waiter woke on the SAME pair the replay applied to.
    assert feed._pending["bk-early-1"][0] is order
    assert "bk-early-1" not in feed._early
    assert fills == ["bk-early-1"]  # exactly one event pair, one callback
    assert getattr(order, "reason", None) != _INDETERMINATE_REASON
    feed.stop()


# ── config surface ─────────────────────────────────────────────────────────

def test_late_fill_threshold_config_default_and_fallback():
    """ForwardTestConfig.late_fill_threshold_s defaults to 30.0 (the
    broker feed's order timeout window); malformed values fall back to
    the class default instead of crashing the callback path."""
    from adapters.ctrader.forward_test_engine import ForwardTestConfig
    assert ForwardTestConfig(symbols=["EURUSD"]).late_fill_threshold_s == 30.0

    with patch.object(ForwardTestEngine, "__init__", return_value=None):
        engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._config = SimpleNamespace(late_fill_threshold_s="not-a-number")
    assert engine._resolve_late_fill_threshold() == 30.0
    engine._config = SimpleNamespace()
    assert engine._resolve_late_fill_threshold() == 30.0
    engine._config = SimpleNamespace(late_fill_threshold_s=-1.0)
    assert engine._resolve_late_fill_threshold() == 30.0
    engine._config = SimpleNamespace(late_fill_threshold_s=0.5)
    assert engine._resolve_late_fill_threshold() == 0.5
