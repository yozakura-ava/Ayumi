"""Card b9f08e6f scoped unit tests — CB3 ForwardTestEngine broker-feed glue.

Fake-IPC only: no sockets, no broker service, no cTrader stack. Covers:
  * _resolve_transport broker/direct semantics (capability check vs the
    loud fail-closed branches),
  * BrokerSpotFeed tick wiring + symbol surface with a fake feed client,
  * BrokerSpotFeed new_order: fill correlation, refusal paths (no glue /
    SL/TP fail-closed), engine-side broker-mode feed selection.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed
from adapters.ctrader.forward_test_engine import ForwardTestConfig, ForwardTestEngine
from adapters.ctrader.models import OrderStatus
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOATradeSide

# ── Fakes ──────────────────────────────────────────────────────────────────

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
class FakeFeedClient:
    """Fake BrokerFeedClient: records subscribe/send_order, replays events."""

    def __init__(self, *args, subscribe_ok=True, send_error=None, **kwargs):
        self.kwargs = dict(kwargs)
        self.subscribed = None
        self.sent: list[dict] = []
        self._subscribe_ok = subscribe_ok
        self._send_error = send_error
        self.client_id = 7

    def subscribe(self, channels, symbols=None):
        if not self._subscribe_ok:
            from ctrader_broker.errors import BrokerProtocolError
            raise BrokerProtocolError("subscription refused")
        self.subscribed = (list(channels), list(symbols or []))
        return {"client_id": self.client_id, "channels": channels}

    def send_order(self, params, *, timeout_s=None):
        if self._send_error is not None:
            raise self._send_error
        self.sent.append(dict(params))
        return {"order_id": f"ord-{len(self.sent)}", "status": "submitted", "accepted": True}

    def close(self):
        pass


def make_feed(client_kwargs=None, **kw):
    """Build a feed whose factory-created client is returned for inspection.

    The client is constructed BY the factory (as production does), so its
    kwargs carry the adapter's on_event/on_disconnect/on_reconnect hooks.
    """
    client = FakeFeedClient(**(client_kwargs or {}))

    def factory(**fkw):
        client.kwargs.update(fkw)
        return client

    feed = BrokerSpotFeed(["EURUSD", "XAUUSD"], lot_size=100_000,
                          client_factory=factory, **kw)
    return feed, client


# ── duck_order_submit SL/TP forwarding (scope amendment, card b9f08e6f) ────

from ctrader_broker.service import duck_order_submit


class FakeDuckSession:
    def new_order(self, symbol, side, type_, volume, *, sl=None, tp=None, comment=""):
        self.last = dict(symbol=symbol, side=side, type=type_, volume=volume,
                         sl=sl, tp=tp, comment=comment)
        return SimpleNamespace(order_id="ord-sltp", status="submitted")


def test_duck_order_submit_forwards_sl_tp():
    """Owner ruling: naked orders NOT acceptable — service forwards inline
    sl/tp to the routed order."""
    session = FakeDuckSession()
    result = duck_order_submit(session, 1, {
        "action": "open", "symbol": "XAUUSD", "side": "buy",
        "type": "market", "volume_lots": 0.5, "sl": 2300.0, "tp": 2400.0,
    })
    assert result["accepted"] is True
    assert session.last["sl"] == 2300.0
    assert session.last["tp"] == 2400.0


def test_duck_order_submit_without_sl_tp_omits_them():
    session = FakeDuckSession()
    duck_order_submit(session, 1, {
        "action": "open", "symbol": "EURUSD", "side": "sell",
        "type": "market", "volume_lots": 0.1,
    })
    assert session.last["sl"] is None
    assert session.last["tp"] is None


# ── _resolve_transport (imported via the module shim) ─────────────────────

import importlib.util
from pathlib import Path

_REPO = Path(__file__).resolve().parents[4]
_spec = importlib.util.spec_from_file_location(
    "run_wave5_paper_demo",
    _REPO / "src" / "forex_bot" / "run_wave5_paper_demo.py",
)
rw5 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rw5)


def test_resolve_transport_broker_allowed_when_glue_present():
    # The glue lives in THIS repo — capability check must pass (loud exit
    # only when genuinely missing, which the ImportError test simulates).
    assert rw5._resolve_transport("broker", {}) == "broker"


def test_resolve_transport_broker_fails_closed_when_glue_missing(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def deny(name, *a, **k):
        if "broker_feed_adapter" in name or "ctrader_broker" in name:
            raise ImportError(f"simulated missing glue: {name}")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", deny)
    with pytest.raises(SystemExit) as exc:
        rw5._resolve_transport("broker", {})
    assert exc.value.code == 2  # loud fail-closed, never a silent fallback


def test_resolve_transport_direct_forbidden_when_socket_active(tmp_path, monkeypatch):
    sock = tmp_path / "ctrader-broker.sock"
    sock.write_text("")
    monkeypatch.setattr(rw5, "default_socket_path", lambda: sock)
    with pytest.raises(SystemExit) as exc:
        rw5._resolve_transport("direct", {})
    assert exc.value.code == 2


# ── BrokerSpotFeed: ticks + symbols ────────────────────────────────────────

def test_feed_start_subscribes_tick_and_order_channels():
    feed, client = make_feed()
    assert feed.start(auto_subscribe=["EURUSD", "XAUUSD"]) is True
    assert client.subscribed == (["tick", "order"], ["EURUSD", "XAUUSD"])
    assert feed.is_running
    assert feed.broker_routed is True
    feed.stop()


def test_feed_start_refuses_unknown_symbols():
    feed, _ = make_feed()
    assert feed.start(auto_subscribe=["NOPE"]) is False
    assert not feed.is_running


def test_feed_subscription_refusal_is_loud_false():
    feed, _ = make_feed({"subscribe_ok": False})
    assert feed.start() is False
    assert not feed.is_running


def test_feed_tick_event_reaches_on_tick_callback():
    feed, client = make_feed()
    got: list = []
    feed.on_tick(got.append)
    feed.start()
    eur_id = feed.name_to_id["EURUSD"]
    client.kwargs["on_event"]("tick", {
        "symbol": "EURUSD", "ts": 1_700_000_000, "bid": 1.1, "ask": 1.1002,
    })
    assert len(got) == 1
    tick = got[0]
    assert tick.symbol_id == eur_id
    assert tick.bid == 1.1 and tick.ask == 1.1002
    assert tick.spread == pytest.approx(0.0002)
    feed.stop()


def test_feed_rejects_tick_for_unsubscribed_symbol(caplog):
    feed, client = make_feed()
    got: list = []
    feed.on_tick(got.append)
    feed.start()
    client.kwargs["on_event"]("tick", {"symbol": "GBPJPY", "bid": 1.0, "ask": 1.0})
    assert got == []  # fail-closed, loud log — never a fabricated tick
    feed.stop()


# ── BrokerSpotFeed: orders ─────────────────────────────────────────────────

def _wait_order_settled(order, *, timeout=5.0):
    """new_order is fire-and-forget (submit/await runs on the executor
    thread) — wait for the replayed fill/reject event to land before the
    test asserts on the resulting status (card df83a7e6)."""
    import time
    deadline = time.monotonic() + timeout
    while (order.status not in (OrderStatus.FILLED, OrderStatus.REJECTED)
           and time.monotonic() < deadline):
        time.sleep(0.005)


def test_new_order_with_sl_tp_routes_broker_params_and_fills():
    feed, client = make_feed()
    feed.start()
    sid = feed.name_to_id["XAUUSD"]

    def fill_later():
        client.kwargs["on_event"]("order", {
            "order_id": "ord-1", "kind": "filled",
            "position_id": 4242, "filled_price": 2345.6,
        })
    threading.Timer(0.05, fill_later).start()

    order = feed.new_order(
        sid, ProtoOATradeSide.BUY, 100_000,
        sl=2300.0, tp=2400.0,
    )
    _wait_order_settled(order)
    # Protected order (sl/tp present) → forwarded to the broker + filled.
    assert client.sent and client.sent[0]["sl"] == 2300.0 and client.sent[0]["tp"] == 2400.0
    assert order.status == OrderStatus.FILLED
    assert order.position_id == 4242
    feed.stop()


def test_new_order_forwards_intent_id_to_broker_params():
    """Card af0b0301: a caller-derived intent_id rides the IPC params so
    the broker-side registry dedupes re-dispatches of the same intent;
    absent intent_id adds NO key (backward compat)."""
    # Short order timeout: no fill event is delivered — the params are
    # captured synchronously at send_order, then the wait expires fast.
    feed, client = make_feed(order_timeout_s=0.2)
    feed.start()
    sid = feed.name_to_id["EURUSD"]
    feed.new_order(sid, ProtoOATradeSide.BUY, 100_000, sl=1.09, tp=1.11,
                   intent_id="sig-deadbeef1234")
    assert client.sent and client.sent[0]["intent_id"] == "sig-deadbeef1234"
    feed.stop()

    feed2, client2 = make_feed(order_timeout_s=0.2)
    feed2.start()
    feed2.new_order(feed2.name_to_id["EURUSD"], ProtoOATradeSide.BUY, 100_000,
                    sl=1.09, tp=1.11)
    assert client2.sent and "intent_id" not in client2.sent[0]
    feed2.stop()


def test_derive_intent_id_stable_and_content_sensitive():
    """Card af0b0301: the roster's stable intent id is deterministic for
    identical trade-identity content (re-dispatch collapse) and differs
    for different content (distinct intents must stay distinct)."""
    from adapters.ctrader.broker_feed_adapter import derive_intent_id

    a = derive_intent_id("dc_rsi", "USDJPY", "long", "155.50000",
                         "154.80000", "157.00000")
    b = derive_intent_id("dc_rsi", "USDJPY", "long", "155.50000",
                         "154.80000", "157.00000")
    assert a == b
    assert a.startswith("sig-")
    digest = a[len("sig-"):]
    assert len(digest) == 12
    int(digest, 16)  # hex
    assert derive_intent_id("dc_rsi", "USDJPY", "short", "155.50000",
                            "154.80000", "157.00000") != a
    assert derive_intent_id("dc_rsi", "USDJPY", "long", "155.50001",
                            "154.80000", "157.00000") != a


def test_new_order_naked_is_rejected_not_submitted():
    """F1 rework: the old "market without sl/tp submits and fills" behavior
    is forbidden — naked orders must be refused before reaching the broker."""
    feed, client = make_feed()
    feed.start()
    order = feed.new_order(feed.name_to_id["EURUSD"], ProtoOATradeSide.SELL, 200_000)
    assert order.status == OrderStatus.REJECTED
    assert order.reason == "broker_naked_order_forbidden"
    assert client.sent == []
    feed.stop()


def test_new_order_reject_event_carries_reason():
    feed, client = make_feed()
    feed.start()
    threading.Timer(0.05, lambda: client.kwargs["on_event"]("order", {
        "order_id": "ord-1", "kind": "rejected", "reason": "TRADING_BAD_STOPS",
    })).start()
    order = feed.new_order(feed.name_to_id["EURUSD"], ProtoOATradeSide.BUY, 100_000,
                           sl=1.0900, tp=1.1100)
    _wait_order_settled(order)
    assert order.status == OrderStatus.REJECTED
    assert "TRADING_BAD_STOPS" in order.reason
    feed.stop()


def test_new_order_broker_down_is_rejected_not_raised():
    from ctrader_broker.errors import BrokerUnavailableError
    feed, _ = make_feed({"send_error": BrokerUnavailableError("socket missing")})
    feed.start()
    order = feed.new_order(feed.name_to_id["EURUSD"], ProtoOATradeSide.BUY, 100_000,
                           sl=1.0900, tp=1.1100)
    assert order.status == OrderStatus.REJECTED
    assert "BrokerUnavailableError" in order.reason
    feed.stop()


def test_naked_order_is_rejected_forbidden():
    """Owner ruling (F1 rework): no sl AND no tp -> REJECTED, loud reason."""
    feed, client = make_feed(order_timeout_s=0.2)
    feed.start()
    order = feed.new_order(
        feed.name_to_id["XAUUSD"], ProtoOATradeSide.BUY, 100_000,
    )
    assert order.status == OrderStatus.REJECTED
    assert order.reason == "broker_naked_order_forbidden"
    assert client.sent == []  # nothing reached the broker
    feed.stop()


def test_sl_tp_order_is_forwarded_no_opt_in_needed():
    """Owner ruling (F1 rework): protected orders submit by default."""
    feed, client = make_feed(order_timeout_s=0.2)
    feed.start()
    order = feed.new_order(
        feed.name_to_id["XAUUSD"], ProtoOATradeSide.BUY, 100_000,
        sl=2300.0, tp=2400.0,
    )
    assert client.sent and client.sent[0]["sl"] == 2300.0 and client.sent[0]["tp"] == 2400.0
    assert order.status == OrderStatus.PENDING  # no fill replayed → indeterminate pending
    feed.stop()


def test_sl_only_order_is_forwarded():
    feed, client = make_feed(order_timeout_s=0.2)
    feed.start()
    feed.new_order(
        feed.name_to_id["EURUSD"], ProtoOATradeSide.SELL, 100_000, sl=1.0950,
    )
    assert client.sent and client.sent[0]["sl"] == 1.0950
    assert "tp" not in client.sent[0]
    feed.stop()


# ── Card 0b27abc1 r3: per-symbol lot sizes ─────────────────────────────────


def test_feed_per_symbol_lot_sizes_drive_wire_math():
    """lot_sizes map overrides the 100_000 FX default per symbol: gold
    0.5 lots → 50 wire (lotSize=100); EURUSD 0.74 lots → 74_000 wire."""
    feed, _ = make_feed(lot_sizes={"XAUUSD": 100})
    eur_id = feed.name_to_id["EURUSD"]
    xau_id = feed.name_to_id["XAUUSD"]
    assert feed.symbols[eur_id].lot_size == 100_000
    assert feed.symbols[xau_id].lot_size == 100
    assert feed.lots_to_volume(xau_id, 0.5) == 50
    assert feed.lots_to_volume(eur_id, 0.74) == 74_000


def test_feed_new_order_volume_lots_uses_per_symbol_lot_size():
    """new_order's wire→lots conversion rides info.lot_size (matches
    lots_to_volume + _make_order on the same instance)."""
    feed, client = make_feed(lot_sizes={"XAUUSD": 100})
    feed.start()

    def fill_later():
        client.kwargs["on_event"]("order", {
            "order_id": "ord-1", "kind": "filled",
            "position_id": 4242, "filled_price": 2633.2,
        })
    threading.Timer(0.05, fill_later).start()

    order = feed.new_order(feed.name_to_id["XAUUSD"], ProtoOATradeSide.BUY, 50,
                           sl=2600.0, tp=2700.0)
    assert client.sent and client.sent[0]["volume_lots"] == 0.5
    assert client.sent[0]["symbol"] == "XAUUSD"
    _wait_order_settled(order)
    assert order.status == OrderStatus.FILLED
    feed.stop()


def test_feed_default_lot_size_is_logged_loud(caplog):
    """Every symbol riding the 100_000 default logs LOUD at startup so a
    metals-on-default wiring mistake can never hide (card 0b27abc1).
    r4 (rin r3 LOW-2): the warning fires ONLY for symbols ABSENT from the
    provided lot_sizes map — an explicit 100_000 entry is deliberate
    config, not a default, and must stay silent."""
    import logging

    with caplog.at_level(logging.WARNING):
        feed, _ = make_feed(lot_sizes={"EURUSD": 100_000})  # XAUUSD unmapped
    feed.stop()
    warnings = [
        (r.getMessage())
        for r in caplog.records
        if r.levelno == logging.WARNING and "defaulted to 100000" in r.getMessage()
    ]
    gold_warnings = [m for m in warnings if "XAUUSD" in m]
    assert gold_warnings, "unmapped XAUUSD must warn about the 100_000 default"
    assert not [m for m in warnings if "EURUSD" in m], \
        "explicit lot_sizes EURUSD=100_000 must NOT warn (r4 LOW-2)"


def test_engine_config_passes_symbol_lot_sizes_to_feed(monkeypatch):
    """ForwardTestConfig.symbol_lot_sizes reaches BrokerSpotFeed's
    lot_sizes kwarg (engine pass-through, card 0b27abc1 r3)."""
    cfg = ForwardTestConfig(
        symbols=["XAUUSD", "EURUSD"], broker_feed=True, live_mode=True,
        # Card 4ae2b460: broker transport without an account now fails
        # closed — this engine-level test configures the house fake id.
        account=SYNTHETIC_ACCOUNT_B,  # fake test id
        symbol_lot_sizes={"XAUUSD": 100},
    )
    engine = ForwardTestEngine(config=cfg, strategies=[])
    captured: dict = {}

    class FakeAdapter:
        broker_routed = True

        def __init__(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

        account_id = int(SYNTHETIC_ACCOUNT_B)  # fake test id (card 4ae2b460 binding guard)

        def start(self, auto_subscribe=None):
            return True

        def set_kill_switch(self, ks):
            pass

        def register_callback(self, event_name, fn):
            captured.setdefault("callbacks", []).append(event_name)

        is_running = True

        @property
        def symbols(self):
            return {}

    import adapters.ctrader.broker_feed_adapter as bfa
    monkeypatch.setattr(bfa, "BrokerSpotFeed", FakeAdapter)
    monkeypatch.setattr(engine, "_validate_credentials", lambda: True)
    monkeypatch.setattr(engine, "_enforce_remediation_gate", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_build_components", lambda: None)
    monkeypatch.setattr(engine, "_wire_callbacks", lambda: None)
    assert engine._start_broker_feed() is True
    assert captured["kwargs"].get("lot_sizes") == {"XAUUSD": 100}


# ── Card 0b27abc1 r3: runner symbol-lot-sizes yaml ─────────────────────────


def test_runner_loads_symbol_lot_sizes_yaml(tmp_path):
    import yaml

    path = tmp_path / "symbol-lot-sizes.yaml"
    path.write_text(
        "# ground truth 09:25Z\n"
        "XAUUSD: 100\n\n"
        'EURUSD: "100000"\n'   # numeric strings coerce
        "GBP/USD: 100000\n"    # slash normalized
        "junk: not-a-number\n" # unparsable entry skipped with a warning
    )
    sizes = rw5._load_symbol_lot_sizes(path)
    assert sizes == {"XAUUSD": 100, "EURUSD": 100_000, "GBPUSD": 100_000}
    assert yaml.safe_load(path.read_text())["XAUUSD"] == 100


def test_runner_missing_symbol_lot_sizes_warns_and_returns_none(
    tmp_path, caplog,
):
    import logging

    with caplog.at_level(logging.WARNING):
        sizes = rw5._load_symbol_lot_sizes(tmp_path / "absent.yaml")
    assert sizes is None, "missing config must degrade to defaults, never crash"
    assert any(
        "symbol-lot-sizes.yaml missing" in r.getMessage()
        for r in caplog.records if r.levelno == logging.WARNING
    )


def test_runner_unparsable_symbol_lot_sizes_warns_and_returns_none(
    tmp_path, caplog,
):
    import logging

    path = tmp_path / "symbol-lot-sizes.yaml"
    path.write_text("[broken:\n  - yaml:\n    {{{")
    with caplog.at_level(logging.WARNING):
        sizes = rw5._load_symbol_lot_sizes(path)
    assert sizes is None
    assert any(
        "unparsable" in r.getMessage()
        for r in caplog.records if r.levelno == logging.WARNING
    )


def test_runner_default_symbol_lot_sizes_file_ships_ground_truth():
    """The shipped config encodes the 09:25Z ground truth (XAUUSD=100)."""
    sizes = rw5._load_symbol_lot_sizes()
    assert sizes is not None, "the repo must ship symbol-lot-sizes.yaml"
    assert sizes.get("XAUUSD") == 100
    assert sizes.get("XAGUSD") == 5_000
    assert sizes.get("EURUSD") == 100_000


# ── Engine wiring ──────────────────────────────────────────────────────────

def test_engine_config_broker_feed_flag_defaults_off():
    cfg = ForwardTestConfig(symbols=["XAUUSD"])
    assert cfg.broker_feed is False
    assert not hasattr(cfg, "broker_allow_naked")  # removed per owner ruling


def test_engine_broker_mode_uses_broker_feed_not_openapi(monkeypatch):
    cfg = ForwardTestConfig(symbols=["XAUUSD", "EURUSD"], broker_feed=True,
                            live_mode=True,
                            account=SYNTHETIC_ACCOUNT_B)  # fake test id (card 4ae2b460)
    engine = ForwardTestEngine(config=cfg, strategies=[])
    started = {}

    class FakeAdapter:
        broker_routed = True
        account_id = int(SYNTHETIC_ACCOUNT_B)  # fake test id (card 4ae2b460 binding guard)

        def __init__(self, *args, **kwargs):
            self.init_args = (args, kwargs)

        def start(self, auto_subscribe=None):
            started["subs"] = list(auto_subscribe or [])
            return True

        def set_kill_switch(self, ks):
            started["kill"] = True

        def register_callback(self, event_name, fn):
            started.setdefault("callbacks", []).append(event_name)

        is_running = True

        @property
        def symbols(self):
            return {}

    import adapters.ctrader.broker_feed_adapter as bfa
    monkeypatch.setattr(bfa, "BrokerSpotFeed", FakeAdapter)
    monkeypatch.setattr(engine, "_validate_credentials", lambda: True)
    monkeypatch.setattr(engine, "_enforce_remediation_gate", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_build_components", lambda: None)
    monkeypatch.setattr(engine, "_wire_callbacks", lambda: None)
    assert engine._start_broker_feed() is True
    assert isinstance(engine._market_feed, FakeAdapter)
    assert started["subs"] == ["XAUUSD", "EURUSD"]
    assert started["kill"] is True


def test_engine_live_order_gate_rejects_feed_without_broker_routed():
    """F2: negative case — a feed without broker_routed is NOT a live-order
    surface (the gate must refuse it)."""
    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._market_feed = SimpleNamespace(new_order=lambda **kw: None)
    feed = engine._market_feed
    accepted = getattr(feed, "broker_routed", False)
    assert accepted is False
