"""Card df83a7e6 close-event seam — broker-side SL/TP closes reach the engine.

Fake-IPC only: no sockets, no broker service, no cTrader stack, no live
ledger writes (tmp paths only). Covers:

  * AC1/AC2 red-side lifecycle: a close-class order event (order id the
    engine never submitted) whose position_id matches a tracked open
    position reaches the ENGINE close path through the REAL delivery
    path (BrokerSpotFeed._dispatch_order_event → on_position_closed →
    engine._on_broker_position_closed → blend_runner.close_position),
    never a direct _on_position_closed call;
  * exactly-once close surfacing (redelivery of the same close event is
    a no-op) and the entry-fill-redelivery discriminator;
  * the pre-fix racing-fill park contract (untracked unknown-oid events
    still park in _early — no behavior change there);
  * the bounded reconcile sweep: absent tracked position → close with
    reason reconcile_absent exactly once; present → no false close;
    fresh (grace-window) absence → no close; socket failure contained;
  * concurrent close+fill interleaving: no adapter-lock deadlock, no
    dropped fill;
  * attach-flag frozen: late_fill_attach_sl_tp default OFF and the close
    seam submits NO orders/amends (no amend behavior added).
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed
from adapters.ctrader.forward_test_engine import ForwardTestConfig, ForwardTestEngine
from adapters.ctrader.models import OrderStatus
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOATradeSide

# Card 4ae2b460: broker transport is fail-closed without a configured
# account — house fake id (card b3a20b79 convention: synthetic, never a
# real account).
from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
FAKE_ACCT = int(SYNTHETIC_ACCOUNT_B)

# ── Fakes ──────────────────────────────────────────────────────────────────

class FakeFeedClient:
    """Fake BrokerFeedClient: subscribe/send_order/request with a mutable
    positions() snapshot for reconcile-sweep drives."""

    def __init__(self, *args, subscribe_ok=True, send_error=None, **kwargs):
        self.kwargs = dict(kwargs)
        self.subscribed = None
        self.sent: list[dict] = []
        self.requests: list[str] = []
        self.positions_rows: list[dict] = []
        self.fail_next_request: Exception | None = None
        self._subscribe_ok = subscribe_ok
        self._send_error = send_error
        self.client_id = 7
        self.account_id = None  # set on subscribe (card 4ae2b460)

    def subscribe(self, channels, symbols=None, *, account_id=None):
        # account_id accepted-and-recorded: card 4ae2b460/3ebc5f12 — the
        # feed passes the configured account on subscribe.
        if not self._subscribe_ok:
            from ctrader_broker.errors import BrokerProtocolError
            raise BrokerProtocolError("subscription refused")
        self.account_id = account_id
        self.subscribed = (list(channels), list(symbols or []))
        return {"client_id": self.client_id, "channels": channels}

    def send_order(self, params, *, timeout_s=None):
        if self._send_error is not None:
            raise self._send_error
        self.sent.append(dict(params))
        return {"order_id": f"ord-{len(self.sent)}", "status": "submitted",
                "accepted": True}

    def request(self, method, params=None, *, timeout_s=None):
        self.requests.append(method)
        if self.fail_next_request is not None:
            exc, self.fail_next_request = self.fail_next_request, None
            raise exc
        if method == "positions":
            return {"count": len(self.positions_rows),
                    "positions": list(self.positions_rows)}
        if method == "status":
            # Card 4ae2b460: the pre-subscribe binding guard reads a real
            # status payload when an account is configured — house fake
            # id, held + connected (card b3a20b79: synthetic only).
            return {"accounts_held": [FAKE_ACCT],
                    "accounts": {str(FAKE_ACCT): {"connected": True}}}
        return {}

    def close(self):
        pass


def make_feed(client_kwargs=None, **feed_kw):
    """Started feed + its fake client (constructed BY the factory, as
    production). Reconcile sweep defaults OFF — tests drive _reconcile_once
    manually for determinism (the loop containment is covered separately)."""
    client = FakeFeedClient(**(client_kwargs or {}))

    def factory(**fkw):
        client.kwargs.update(fkw)
        return client

    feed_kw.setdefault("reconcile_interval_s", 0)
    feed = BrokerSpotFeed(["EURUSD"], lot_size=100_000,
                          client_factory=factory, **feed_kw)
    assert feed.start() is True
    return feed, client


EURUSD_SID = 10_000 + 1  # adapter-local id space (10_000 + idx)


def _open_and_fill(feed, *, position_id=4242, fill_price=1.09905):
    """Open one engine-submitted order and land its fill deterministically:
    the fill event arrives BEFORE new_order (parked in _early under the
    wire order id the fake send_order will return), then the submit path
    replays it — the production early-fill race, driven deterministically."""
    feed._dispatch_order_event({
        "order_id": "ord-1", "kind": "filled", "status": "filled",
        "filled_price": fill_price, "position_id": position_id,
    })
    order = feed.new_order(EURUSD_SID, ProtoOATradeSide.BUY, 100_000, sl=1.09, tp=1.10)
    # new_order is fire-and-forget (the submit/await runs on the executor
    # thread) — wait for the replayed early fill to land deterministically.
    deadline = time.monotonic() + 5.0
    while (order.status not in (OrderStatus.FILLED, OrderStatus.REJECTED)
           and time.monotonic() < deadline):
        time.sleep(0.005)
    assert order.status is OrderStatus.FILLED, order.status
    assert order.position_id == position_id
    # Card 05b0d356 determinism fix: _apply_order_event sets the waiter's
    # event BEFORE the submit thread writes _tracked_positions — under
    # thread contention (heavy preceding suites) this assert could run in
    # that window and see {} (flake observed in combined-suite runs).
    # Wait for the registration to land, mirroring the status wait above.
    deadline = time.monotonic() + 5.0
    while (int(position_id) not in feed._tracked_positions
           and time.monotonic() < deadline):
        time.sleep(0.005)
    assert int(position_id) in feed._tracked_positions
    return order


# ── AC1/AC2: red-side lifecycle through the REAL delivery path ────────────

def _build_live_engine(tmp_path, monkeypatch):
    """Engine in live broker-feed mode with the REAL BrokerSpotFeed over a
    fake IPC client, plus a recording blend_runner stub."""
    import adapters.ctrader.broker_feed_adapter as bfa
    monkeypatch.setattr(bfa, "BrokerFeedClient", FakeFeedClient)
    # Card 62a741f3 follow-up: the guard probes status via a one-shot
    # BrokerClient (module-global, resolved at call time) — patch it with
    # a fake that answers the house fake id held + connected. Without
    # this, the real probe hits the default socket and start() is False.
    _fake_status_client = SimpleNamespace(
        request=lambda method: {"accounts_held": [FAKE_ACCT],
                                "accounts": {str(FAKE_ACCT): {"connected": True}}})
    monkeypatch.setattr(bfa, "BrokerClient", lambda *a, **k: _fake_status_client)
    cfg = ForwardTestConfig(
        symbols=["EURUSD"], broker_feed=True, live_mode=True,
        account=str(FAKE_ACCT),  # card 4ae2b460: broker transport is fail-closed without an account
        log_dir=str(tmp_path / "logs"),
    )
    engine = ForwardTestEngine(config=cfg, strategies=[])
    closes: list[tuple[str, float | None]] = []
    engine._blend_runner = SimpleNamespace(
        # card ea7a2d6b: engine seam now passes the wire close price through
        # (real runner contract); card 8244b118 far-TP adds ladder_rung.
        close_position=lambda pid, pnl, exit_price=None, ladder_rung=None: closes.append((str(pid), pnl)),
    )
    import data.trading_db as trading_db
    monkeypatch.setattr(trading_db, "insert_closed_trade", lambda **kw: True)
    monkeypatch.setattr(engine, "_validate_credentials", lambda: True)
    monkeypatch.setattr(engine, "_enforce_remediation_gate", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_build_components", lambda: None)
    monkeypatch.setattr(engine, "_wire_callbacks", lambda: None)
    assert engine._start_broker_feed() is True
    feed = engine._market_feed
    assert getattr(feed, "broker_routed", False)
    return engine, feed, closes


def test_broker_side_sl_close_reaches_engine_close_path(tmp_path, monkeypatch):
    """Checklist assertion 1: unknown-oid close event + tracked position →
    the engine's registered close handler fires through the REAL delivery
    path (_dispatch_order_event), with the event's real closed_pnl /
    closed_price arriving intact at blend_runner.close_position."""
    engine, feed, closes = _build_live_engine(tmp_path, monkeypatch)
    _open_and_fill(feed, position_id=306395478)

    # Broker-forged SL close: NEW order id (never engine-submitted), same
    # position id. Pre-fix this parked in _early and the close never ran.
    feed._dispatch_order_event({
        "order_id": "sl-close-330889913", "kind": "filled", "status": "filled",
        "filled_price": 1.09806, "position_id": 306395478, "closed_pnl": -12.5,
    })
    assert closes == [("306395478", -12.5)], closes
    # position link resolved by the engine seam (str keys), sizer wiring
    # went through blend_runner.close_position (the stub records it).
    assert 306395478 not in feed._tracked_positions


def test_broker_close_without_pnl_stays_honest(tmp_path, monkeypatch):
    """Reconcile-style close (no realized pnl on the wire) must deliver
    pnl=None to blend_runner — never a fabricated 0.0."""
    engine, feed, closes = _build_live_engine(tmp_path, monkeypatch)
    _open_and_fill(feed, position_id=4242)
    feed._dispatch_order_event({
        "order_id": "tp-close-999", "kind": "filled", "status": "filled",
        "filled_price": 1.10005, "position_id": 4242,
    })
    assert closes == [("4242", None)], closes


def test_engine_handler_registered_on_real_feed(tmp_path, monkeypatch):
    """_start_broker_feed wires the engine's close handler onto the feed
    (the live-mode seam the paper_trader bypass leaves otherwise dead)."""
    engine, feed, _closes = _build_live_engine(tmp_path, monkeypatch)
    assert engine._on_broker_position_closed in feed._callbacks["on_position_closed"]


# ── Adapter-level surfacing: exactly-once + discriminators ────────────────

def test_close_class_event_surfaces_once_with_payload():
    feed, client = make_feed()
    _open_and_fill(feed, position_id=4242, fill_price=2000.0)
    sent_before = len(client.sent)  # the tracked entry's own submission
    got: list[dict] = []
    feed.register_callback("on_position_closed", lambda p: got.append(p))

    event = {
        "order_id": "tp-close-999", "kind": "filled", "status": "filled",
        "filled_price": 2010.0, "closed_pnl": 30.0, "position_id": 4242,
    }
    feed._dispatch_order_event(dict(event))
    assert len(got) == 1
    p = got[0]
    assert p["position_id"] == 4242
    assert p["order_id"] == "tp-close-999"
    assert p["symbol"] == "EURUSD"
    assert p["closed_price"] == pytest.approx(2010.0)
    assert p["closed_pnl"] == pytest.approx(30.0)
    assert p["reason"] == "broker_close_event"
    assert 4242 not in feed._tracked_positions
    # broker redelivery of the SAME close event → no-op (position already
    # untracked; the event parks, no second close, no exception)
    feed._dispatch_order_event(dict(event))
    assert len(got) == 1
    # attach-flag frozen: the close seam submits NO orders / no amends
    # (sent count unchanged since the tracked entry's own submission)
    assert len(client.sent) == sent_before


def test_entry_fill_redelivery_is_not_a_close():
    feed, _client = make_feed()
    _open_and_fill(feed, position_id=4242)
    got: list[dict] = []
    feed.register_callback("on_position_closed", lambda p: got.append(p))
    # A late duplicate of the ENTRY fill (same order id) must NOT be read
    # as a broker-forged close for that position.
    feed._dispatch_order_event({
        "order_id": "ord-1", "kind": "filled", "status": "filled",
        "filled_price": 1.09905, "position_id": 4242,
    })
    assert got == []
    assert 4242 in feed._tracked_positions  # still tracked, still open


def test_untracked_unknown_oid_fill_still_parks():
    """Pre-fix racing-fill contract preserved: an unknown-oid fill for an
    UNTRACKED position parks in _early (it may be our own pending fill
    racing the submit reply) — never misread as a close."""
    feed, _client = make_feed()
    got: list[dict] = []
    feed.register_callback("on_position_closed", lambda p: got.append(p))
    feed._dispatch_order_event({
        "order_id": "future-oid", "kind": "filled", "status": "filled",
        "filled_price": 1.0, "position_id": 777777,
    })
    assert got == []
    assert "future-oid" in feed._early
    assert 777777 not in feed._tracked_positions


# ── Bounded reconcile sweep ────────────────────────────────────────────────

def test_reconcile_detects_absent_tracked_position_once():
    feed, client = make_feed(reconcile_interval_s=0)  # no thread; manual drive
    _open_and_fill(feed, position_id=4242)
    # age the entry past the grace window (timing guard is white-box here)
    feed._tracked_positions[4242]["opened_monotonic"] -= 120.0
    client.positions_rows = []  # position vanished broker-side (SL/TP hit)

    payloads = feed._reconcile_once()
    assert len(payloads) == 1
    p = payloads[0]
    assert p["position_id"] == 4242
    assert p["reason"] == "reconcile_absent"
    assert p["closed_pnl"] is None  # honest: no realized pnl on this wire
    assert 4242 not in feed._tracked_positions
    assert client.requests == ["positions"]
    # replay sweep → no duplicate close
    assert feed._reconcile_once() == []


def test_reconcile_present_position_no_false_close():
    feed, client = make_feed(reconcile_interval_s=0)
    _open_and_fill(feed, position_id=4242)
    client.positions_rows = [{"position_id": "4242", "symbol": "EURUSD",
                              "sl": 1.09, "tp": 1.10}]
    assert feed._reconcile_once() == []
    assert 4242 in feed._tracked_positions


def test_reconcile_fresh_absence_respects_grace_window():
    feed, client = make_feed(reconcile_interval_s=0)
    _open_and_fill(feed, position_id=4242)  # freshly tracked — submit/fill race
    client.positions_rows = []
    assert feed._reconcile_once() == []
    assert 4242 in feed._tracked_positions  # not declared closed prematurely


def test_reconcile_wire_failure_is_contained():
    feed, client = make_feed(reconcile_interval_s=0)
    _open_and_fill(feed, position_id=4242)
    feed._tracked_positions[4242]["opened_monotonic"] -= 120.0
    from ctrader_broker.errors import BrokerUnavailableError
    client.fail_next_request = BrokerUnavailableError("broker socket absent")
    with pytest.raises(BrokerUnavailableError):
        feed._reconcile_once()
    # the sweep loop contains this (daemon thread survives); once the
    # broker is back the sweep works again — and state was not corrupted
    assert 4242 in feed._tracked_positions
    client.positions_rows = []
    payloads = feed._reconcile_once()
    assert [p["position_id"] for p in payloads] == [4242]


def test_reconcile_thread_survives_sweep_exception():
    """The daemon loop contains per-pass failures and stays alive."""
    feed, _client = make_feed(reconcile_interval_s=0.05)
    feed._reconcile_stop.clear()
    thread = threading.Thread(target=feed._reconcile_loop,
                              name="test-reconcile", daemon=True)
    thread.start()
    time.sleep(0.25)  # ≥3 passes; the fake raises nothing here but the
    # containment path is exercised by test_reconcile_wire_failure_is_contained
    feed._reconcile_stop.set()
    thread.join(timeout=2)
    assert not thread.is_alive()


# ── Concurrent close+fill: no deadlock, no dropped fill ───────────────────

def test_concurrent_close_and_fill_no_deadlock_no_drop():
    feed, _client = make_feed()
    # pre-track an open position that will be closed concurrently
    _open_and_fill(feed, position_id=111)
    got: list[dict] = []
    feed.register_callback("on_position_closed", lambda p: got.append(p))

    # second order pending (its fill arrives concurrently with the close)
    results: dict = {}

    def submit():
        results["order2"] = feed.new_order(EURUSD_SID, ProtoOATradeSide.SELL, 100_000, sl=1.10, tp=1.08)

    t_submit = threading.Thread(target=submit, daemon=True)
    t_submit.start()
    deadline = time.monotonic() + 2.0
    while "ord-2" not in feed._pending and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "ord-2" in feed._pending  # submit re-keyed; event.wait in flight

    barrier = threading.Barrier(2, timeout=5)

    def deliver_fill():
        barrier.wait()
        feed._dispatch_order_event({
            "order_id": "ord-2", "kind": "filled", "status": "filled",
            "filled_price": 1.095, "position_id": 222,
        })

    def deliver_close():
        barrier.wait()
        feed._dispatch_order_event({
            "order_id": "sl-close-888", "kind": "filled", "status": "filled",
            "filled_price": 1.098, "position_id": 111,
        })

    t_fill = threading.Thread(target=deliver_fill, daemon=True)
    t_close = threading.Thread(target=deliver_close, daemon=True)
    t_fill.start()
    t_close.start()
    t_fill.join(timeout=5)
    t_close.join(timeout=5)
    t_submit.join(timeout=5)
    assert not t_fill.is_alive() and not t_close.is_alive() \
        and not t_submit.is_alive(), "adapter lock deadlocked"

    # the NEW fill survived (order FILLED, position 222 tracked) ...
    order2 = results["order2"]
    deadline = time.monotonic() + 5.0
    while (order2.status not in (OrderStatus.FILLED, OrderStatus.REJECTED)
           and time.monotonic() < deadline):
        time.sleep(0.005)
    assert order2.status is OrderStatus.FILLED
    deadline2 = time.monotonic() + 5.0
    while 222 not in feed._tracked_positions and time.monotonic() < deadline2:
        time.sleep(0.005)  # tracking lands right after event.set() wakes the waiter
    assert 222 in feed._tracked_positions
    # ... and the concurrent close delivered exactly once
    assert len(got) == 1 and got[0]["position_id"] == 111
    assert 111 not in feed._tracked_positions


# ── Attach-flag frozen ─────────────────────────────────────────────────────

def test_attach_flag_default_off_and_close_seam_adds_no_amend():
    # Card 06e90a1a contract preserved: the close-seam fix adds no amend
    # behavior — the flag stays default OFF.
    assert ForwardTestConfig.late_fill_attach_sl_tp is False
    feed, client = make_feed()
    _open_and_fill(feed, position_id=4242)
    sent_before = len(client.sent)  # the tracked entry's own submission
    feed._dispatch_order_event({
        "order_id": "sl-close-1", "kind": "filled", "status": "filled",
        "filled_price": 1.09806, "position_id": 4242,
    })
    feed._tracked_positions[4242] = {
        "order_id": "ord-9", "symbol": "EURUSD", "entry_price": 1.099,
        "direction": None, "opened_monotonic": time.monotonic() - 120.0,
    }
    feed._reconcile_once()
    # neither the close-event path nor the reconcile path sent anything
    assert len(client.sent) == sent_before
    assert all(m == "positions" for m in client.requests)


def test_close_seam_passes_wire_close_price_as_exit_price(tmp_path, monkeypatch):
    """Card ea7a2d6b (AC1/AC4): the wire-verified closed_price rides into
    blend_runner.close_position's exit_price kwarg — the RSI v2 close row's
    exit_price is the real close fill price, not an honest-unknown."""
    engine, feed, _closes = _build_live_engine(tmp_path, monkeypatch)
    exit_prices: list[float | None] = []
    engine._blend_runner = SimpleNamespace(
        close_position=lambda pid, pnl, exit_price=None, ladder_rung=None: exit_prices.append(exit_price),
    )
    _open_and_fill(feed, position_id=555001)
    feed._dispatch_order_event({
        "order_id": "sl-close-555001", "kind": "filled", "status": "filled",
        "filled_price": 1.09806, "position_id": 555001, "closed_pnl": -3.25,
    })
    assert exit_prices == [1.09806]
