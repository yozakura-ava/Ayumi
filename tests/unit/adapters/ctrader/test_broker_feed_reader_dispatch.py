"""Card 24e030b9 scoped unit tests — order-event reader/dispatch contention
mitigation in BrokerSpotFeed.

The IPC reader thread (BrokerFeedClient._read_loop → _handle_frame) also
correlates send-order replies; running fill/reject verdict application and
its callbacks inline there serializes reply delivery behind slow callbacks
(the bar-close contention window). These tests pin:

  * order events are applied OFF the calling (reader) thread, on the
    ordered single-worker ``broker-order-events`` executor,
  * queued events still apply in wire arrival order,
  * stop() drains queued verdicts BEFORE failing pending orders,
  * slow callbacks never stall the caller of the event hook,
  * AYUMI_INLINE_ORDER_EVENTS=1 restores the pre-card inline path
    (bench/diagnostic opt-out only).

Fake-IPC only: no sockets, no broker service, no cTrader stack.
"""

from __future__ import annotations

import threading
import time
import weakref

import pytest

from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed
from adapters.ctrader.models import OrderStatus
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOATradeSide

# Feeds created by make_feed(), tracked so the autouse
# teardown below can close them even when an assertion fails mid-test
# (card c4c2fbd0: un-stopped feeds leak the broker-reconcile thread parked on
# _reconcile_stop.wait at broker_feed_adapter.py:1498 and the idle
# broker-order-submit executor workers; enough leaked feeds poisoned the
# full tests/unit run). Weakrefs so already-closed feeds drop out naturally.

_LIVE_FEEDS: list[weakref.ReferenceType] = []


class FakeFeedClient:
    """Fake BrokerFeedClient: records subscribe/send_order, replays events."""

    def __init__(self, *args, **kwargs):
        self.kwargs = dict(kwargs)
        self.subscribed = None
        self.sent: list[dict] = []
        self.client_id = 7

    def subscribe(self, channels, symbols=None):
        self.subscribed = (list(channels), list(symbols or []))
        return {"client_id": self.client_id, "channels": channels}

    def send_order(self, params, *, timeout_s=None):
        self.sent.append(dict(params))
        return {
            "order_id": f"ord-{len(self.sent)}",
            "status": "submitted",
            "accepted": True,
        }

    def close(self):
        pass


def make_feed():
    client = FakeFeedClient()

    def factory(**fkw):
        client.kwargs.update(fkw)
        return client

    feed = BrokerSpotFeed(["EURUSD"], lot_size=100_000, client_factory=factory)
    _LIVE_FEEDS.append(weakref.ref(feed))
    feed.start()
    return feed, client


@pytest.fixture(autouse=True)
def _bounded_broker_feed_teardown():
    """Card c4c2fbd0 test isolation: close every feed this test created,
    even when the test fails before its inline feed.stop()/close().

    close() is bounded by construction (reconcile join timeout=3s,
    executor shutdown with cancel_futures), so this teardown can never
    reproduce the original unbounded hang. If a reconcile thread is
    STILL alive after close, dump all thread stacks and fail loudly
    instead of leaving a parked daemon behind for the next test.
    """
    yield
    while _LIVE_FEEDS:
        ref = _LIVE_FEEDS.pop()
        feed = ref()
        if feed is None:
            continue
        feed.close()
        thread = feed._reconcile_thread
        if thread is not None and thread.is_alive():
            import faulthandler
            import sys

            faulthandler.dump_traceback(file=sys.stderr)
            raise AssertionError(
                f"broker-reconcile thread {thread.name!r} still alive after "
                "bounded feed.close() — leaked sweep thread would park the "
                "suite on _reconcile_stop.wait (broker_feed_adapter.py:1498)"
            )


def _make_open_order(feed, client):
    """One accepted pending order (ord-N keyed under its wire id)."""
    order = feed.new_order(
        feed.name_to_id["EURUSD"], ProtoOATradeSide.BUY, 100_000,
        sl=1.08, tp=1.12,
    )
    deadline = time.monotonic() + 5.0
    while not order.order_id and time.monotonic() < deadline:
        time.sleep(0.005)
    assert order.order_id, "fake broker never accepted the order"
    return order


def test_order_event_application_is_off_reader_thread():
    feed, client = make_feed()
    order = _make_open_order(feed, client)
    applied = threading.Event()
    gate = threading.Event()
    threads: list[threading.Thread] = []

    def cb(o, data):
        gate.wait(timeout=5.0)  # deterministic: callback cannot complete early
        threads.append(threading.current_thread())
        applied.set()

    feed.register_callback("on_order_filled", cb)
    # Simulate the IPC reader thread delivering the fill frame: the hook
    # must return without running the (potentially slow) callback inline.
    client.kwargs["on_event"]("order", {
        "order_id": order.order_id, "kind": "filled",
        "position_id": 4242, "filled_price": 1.0965,
    })
    assert not applied.is_set(), (
        "order event applied inline on the caller (reader) thread — "
        "contention window re-opened"
    )
    gate.set()
    assert feed.drain_order_events(timeout_s=5.0)
    assert applied.wait(timeout=5.0)
    assert order.status == OrderStatus.FILLED
    assert order.position_id == 4242
    assert threads[0].name.startswith("broker-order-events")
    feed.stop()


def test_queued_order_events_apply_in_arrival_order():
    feed, client = make_feed()
    o1 = _make_open_order(feed, client)
    o2 = _make_open_order(feed, client)
    seen: list[str] = []
    lock = threading.Lock()

    def cb(o, data):
        with lock:
            seen.append(o.order_id)

    feed.register_callback("on_order_filled", cb)
    # Queue both verdicts before the worker runs them.
    client.kwargs["on_event"]("order", {
        "order_id": o1.order_id, "kind": "filled",
        "position_id": 111, "filled_price": 1.09,
    })
    client.kwargs["on_event"]("order", {
        "order_id": o2.order_id, "kind": "filled",
        "position_id": 222, "filled_price": 1.10,
    })
    assert feed.drain_order_events(timeout_s=5.0)
    deadline = time.monotonic() + 5.0
    while len(seen) < 2 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert seen == [o1.order_id, o2.order_id], "verdict order must follow wire order"
    assert o1.status == OrderStatus.FILLED and o2.status == OrderStatus.FILLED
    feed.stop()


def test_stop_drains_queued_verdict_before_feed_stopped():
    feed, client = make_feed()
    order = _make_open_order(feed, client)
    client.kwargs["on_event"]("order", {
        "order_id": order.order_id, "kind": "filled",
        "position_id": 4242, "filled_price": 1.0965,
    })
    # stop() races the queued fill: the drain inside stop() must let the
    # real verdict win over the synthetic feed_stopped rejection.
    feed.stop()
    deadline = time.monotonic() + 5.0
    while order.status not in (OrderStatus.FILLED, OrderStatus.REJECTED) \
            and time.monotonic() < deadline:
        time.sleep(0.005)
    assert order.status == OrderStatus.FILLED, (
        f"queued verdict lost to feed_stopped (reason={order.reason!r})"
    )


def test_slow_callbacks_do_not_stall_the_event_hook_caller():
    """The contention-window regression guard: the reader thread's event
    hook returns promptly even while slow verdict callbacks are queued."""
    feed, client = make_feed()
    o1 = _make_open_order(feed, client)
    o2 = _make_open_order(feed, client)
    o3 = _make_open_order(feed, client)

    def slow_cb(o, data):  # noqa: ARG001 — signature is the surface
        time.sleep(0.15)

    feed.register_callback("on_order_filled", slow_cb)
    started = time.monotonic()
    for o, pid in ((o1, 1), (o2, 2), (o3, 3)):
        client.kwargs["on_event"]("order", {
            "order_id": o.order_id, "kind": "filled",
            "position_id": pid, "filled_price": 1.09,
        })
    hook_elapsed = time.monotonic() - started
    # Inline (pre-card) behavior would serialize 3 × 150ms of callback work
    # on the caller's thread; the dispatched path only enqueues.
    assert hook_elapsed < 0.3, (
        f"event hook blocked {hook_elapsed:.3f}s on queued callbacks — "
        "reader thread contention window re-opened"
    )
    assert feed.drain_order_events(timeout_s=5.0)
    feed.stop()


def test_inline_env_opt_out_restores_synchronous_application(monkeypatch):
    monkeypatch.setenv("AYUMI_INLINE_ORDER_EVENTS", "1")
    feed, client = make_feed()
    order = _make_open_order(feed, client)
    applied = threading.Event()
    feed.register_callback("on_order_filled", lambda o, d: applied.set())
    client.kwargs["on_event"]("order", {
        "order_id": order.order_id, "kind": "filled",
        "position_id": 4242, "filled_price": 1.0965,
    })
    assert applied.is_set(), "inline opt-out must apply synchronously"
    assert order.status == OrderStatus.FILLED
    assert feed.drain_order_events() is True
    feed.stop()
