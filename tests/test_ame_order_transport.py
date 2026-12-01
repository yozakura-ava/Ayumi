"""AME Slice E order-transport tests — CtraderOrderTransport at the
SessionLayer/EG seam (card 3befa5e6).

Covers the seven contract behaviours:

(a) EG submit -> transport -> journaled order_ref behind RiskAuthority;
    risk-rejection never reaches the transport.
(b) fill callback -> position tracker + ExecutionEventHandler + journal
    routing.
(c) rejected order -> terminal status surfaced + on_order_rejected routed.
(d) close_position passthrough incl. symbol_id resolution.
(e) registry resolution order (resolved once, cached; injected precedence)
    + GatewayError retained verbatim when neither injected nor registered.
(f) mock path: build_session_layer(mock=True) + compose_session_transport
    -> None and NOTHING registered.
(g) real-path composition: SessionLayer with a feed_factory fake ->
    acquire_session returns a handle with order_transport set and EG
    resolves it end-to-end.

SESSION GATE: mock-only, zero network, zero contact with account ACCT_SLOT_A.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import ame_execution_gateway as aegw
import ame_journal as ajrn
import ame_kill_switch as akill
import ame_risk as arisk
import ame_session_layer as asl
from adapters.ctrader.execution_event_handler import ExecutionEventHandler
from adapters.ctrader.models import Order, OrderStatus, OrderType
from adapters.ctrader.position_tracker import PositionTracker
from core.types import TradeDirection

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)

NOW = datetime(2026, 11, 27, 14, 0, tzinfo=timezone.utc)

SYMBOL_IDS = {"EURUSD": 1, "GBPUSD": 2}

#: Verbatim Slice C GatewayError message (AC 3: retained, never reworded).
_UNWIRED_MESSAGE = (
    "ExecutionGateway has no order transport wired — the real "
    "cTrader order transport composes at SessionLayer/EG during "
    "cutover (Slice E, AME-17); inject `transport` for tests/mock"
)


# ---------------------------------------------------------------------------
# Fixtures / seams
# ---------------------------------------------------------------------------


class FakeFeed:
    """Duck-typed OpenApiSpotFeed order surface with synchronous callbacks.

    Implements resolve_symbol_id / send_order / close_position /
    register_callback and triggers registered callbacks inline (the real
    feed dispatches through a thread pool — irrelevant for these tests).
    Returns REAL ``models.Order`` objects with a controllable terminal
    status so the transport's status mapping is exercised against the live
    enum.
    """

    def __init__(
        self, *, status=OrderStatus.FILLED, fill_price=1.10005, position_id=9001
    ) -> None:
        self._symbol_ids = dict(SYMBOL_IDS)
        self._callbacks: dict[str, list] = {}
        self.sent: list[Order] = []
        self.closes: list[tuple] = []
        self._counter = 0
        self.next_status = status
        self.next_fill_price = fill_price
        self.next_position_id = position_id

    # ── order surface (exact real-feed signatures) ──────────────────────────

    def resolve_symbol_id(self, name: str) -> int:
        sid = self._symbol_ids.get(name)
        if sid is None:
            raise ValueError(f"Symbol '{name}' not found")
        return sid

    def send_order(
        self, symbol, direction, order_type, volume,
        price=None, stop_loss=None, take_profit=None, comment="",
    ) -> Order:
        self._counter += 1
        order = Order(
            order_id=f"ord-{self._counter}",
            symbol=symbol,
            direction=direction,
            order_type=order_type,
            volume=float(volume),
            price=price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            status=self.next_status,
            comment=comment,
        )
        if self.next_status is OrderStatus.FILLED:
            order.filled_price = self.next_fill_price
            order.position_id = self.next_position_id
        elif self.next_status is OrderStatus.REJECTED:
            order.reason = "MARKET_CLOSED"
        self.sent.append(order)
        return order

    def close_position(self, position_id, volume, *, symbol_id=None) -> bool:
        self.closes.append((position_id, volume, symbol_id))
        return True

    # ── event surface ────────────────────────────────────────────────────────

    def register_callback(self, event_name: str, fn) -> None:
        existing = self._callbacks.setdefault(event_name, [])
        if fn not in existing:
            existing.append(fn)

    def trigger(self, event_name: str, *args) -> None:
        for cb in list(self._callbacks.get(event_name, [])):
            cb(*args)


def _bootable(feed: FakeFeed) -> FakeFeed:
    """Attach the session-layer start surface onto a FakeFeed."""
    feed.validate_wiring = lambda: None
    feed.state_manager = SimpleNamespace()
    feed.start = lambda auto_subscribe: True
    feed.stop = lambda: None
    return feed


def _creds(account_id=ACCT_SLOT_A):
    return SimpleNamespace(
        client_id="cid", client_secret="sec", access_token="tok",
        refresh_token="ref", account_id=account_id, trader_login=1,
        expires_at=None,
    )


def _wired(tmp_path, *, transport=None, initial=10_000.0):
    journal = ajrn.JournalBus(tmp_path)
    kill = akill.KillSwitch(tmp_path / "kill_state.json", journal=journal)
    kill.load(now=NOW)
    risk = arisk.RiskAuthority(
        initial_balance=initial, kill_switch=kill, journal=journal,
        positions_provider=lambda: 0, now=NOW,
    )
    gateway = aegw.ExecutionGateway(risk=risk, journal=journal, transport=transport)
    return gateway, risk, journal, kill


def _req(strategy_id="s1", symbol="EURUSD", tf=5, risk_fraction=0.004,
         side="buy", volume=0.01, reason="signal bar-close"):
    return aegw.OrderRequest(
        strategy_id=strategy_id, symbol=symbol, tf=tf, side=side,
        volume=volume, risk_fraction=risk_fraction, reason=reason,
    )


def _payload(**overrides):
    payload = {
        "label": "ame:s1", "strategy_id": "s1", "symbol": "EURUSD", "tf": 5,
        "side": "BUY", "volume": 0.01, "risk_fraction": 0.004,
        "reason": "signal bar-close", "ts": "2026-11-27T14:00:00+00:00",
    }
    payload.update(overrides)
    return payload


@pytest.fixture(autouse=True)
def _clean_transport_registry():
    """The transport source is process-global — clear around every test."""
    aegw.clear_transport_source()
    yield
    aegw.clear_transport_source()


# ---------------------------------------------------------------------------
# (a) EG submit -> transport -> journaled order_ref, behind RiskAuthority
# ---------------------------------------------------------------------------


def test_submit_through_transport_journals_broker_ref(tmp_path):
    feed = FakeFeed()
    transport = asl.CtraderOrderTransport(feed=feed)
    gateway, risk, journal, _ = _wired(tmp_path, transport=transport)
    result = gateway.submit(_req(strategy_id="kz-eurusd"), now=NOW)
    assert result["submitted"] is True
    assert result["label"] == "ame:kz-eurusd"
    assert len(feed.sent) == 1
    sent = feed.sent[0]
    assert sent.direction is TradeDirection.LONG          # buy -> LONG
    assert sent.volume == pytest.approx(0.01)             # LOTS passthrough
    assert sent.order_type is OrderType.MARKET
    assert sent.comment == "ame:kz-eurusd"
    rows = journal.read_rows(ajrn.ORDERS)
    assert rows and rows[-1]["order_ref"] == str(sent.position_id)
    assert risk.caps_usage(now=NOW)["trades_used_today"] == 1


def test_sell_side_maps_to_short(tmp_path):
    feed = FakeFeed()
    transport = asl.CtraderOrderTransport(feed=feed)
    gateway, _, _, _ = _wired(tmp_path, transport=transport)
    assert gateway.submit(_req(side="sell"), now=NOW)["submitted"] is True
    assert feed.sent[0].direction is TradeDirection.SHORT


def test_risk_rejection_never_reaches_transport(tmp_path):
    """Mirror of test_rejected_submit_never_reaches_transport, with the real
    composed transport behind the gate."""
    feed = FakeFeed()
    transport = asl.CtraderOrderTransport(feed=feed)
    gateway, risk, journal, kill = _wired(tmp_path, transport=transport)
    risk.update_account_state(equity=9_600.0, balance=9_600.0, now=NOW)  # -4%
    result = gateway.submit(_req(strategy_id="s1"), now=NOW)
    assert result["submitted"] is False
    assert result["gate"] == "kill_switch"
    assert kill.latched is True
    assert feed.sent == [], "rejected order must NOT reach the transport"
    rejects = journal.read_rows(ajrn.REJECTIONS)
    assert rejects and rejects[-1]["gate"] == "kill_switch"


# ---------------------------------------------------------------------------
# (b) fill callback -> tracker + handler + journal routing
# ---------------------------------------------------------------------------


def _fill_message(client_order_id):
    return SimpleNamespace(
        payloadType=2126,                    # ProtoOAExecutionEvent
        executionType=3,                     # ORDER_FILLED
        order=SimpleNamespace(
            clientOrderId=client_order_id, orderId=client_order_id,
            executionPrice=1.10005, positionId=9001,
        ),
        deal=SimpleNamespace(executionPrice=1.10005, positionId=9001),
        position=None,
    )


def test_fill_callback_routes_tracker_handler_journal(tmp_path):
    feed = FakeFeed()
    journal = ajrn.JournalBus(tmp_path)
    filled_results: list = []
    handler = ExecutionEventHandler(on_filled=filled_results.append)
    tracker = PositionTracker(feed)          # REAL tracker, real assertions
    transport = asl.CtraderOrderTransport(
        feed=feed, journal_bus=journal, position_tracker=tracker,
        exec_handler=handler,
    )
    transport(_payload())                    # submit first (attribution map)
    order = feed.sent[0]
    # correlation, as OrderGateway does: client_msg_id + clientOrderId
    handler.register_pending(order.order_id, client_order_id=order.order_id)

    feed.trigger("on_order_filled", order, _fill_message(order.order_id))

    # 1) position tracker routed with the exact live signature -> real position
    pos = tracker.get_position(9001)
    assert pos is not None, "fill must open a tracked position"
    assert pos.symbol == "EURUSD"
    assert pos.direction == "long"
    assert pos.volume == pytest.approx(0.01)
    assert pos.entry_price == pytest.approx(1.10005)

    # 2) ExecutionEventHandler routed -> its on_filled fired with a FILLED result
    assert filled_results and filled_results[0].status.name == "FILLED"
    assert filled_results[0].order_id == order.order_id

    # 3) observability fill row journaled (open_position=False: EG's submit
    #    row already claims the position — no AME-15 double-count)
    fills = [
        r for r in journal.read_rows(ajrn.ORDERS)
        if r.get("detail", {}).get("event") == "on_order_filled"
    ]
    assert fills and fills[-1]["order_ref"] == "9001"
    assert fills[-1]["open_position"] is False
    assert fills[-1]["strategy_id"] == "s1"


def test_transport_composes_default_collaborators():
    feed = FakeFeed()
    transport = asl.CtraderOrderTransport(feed=feed)
    assert isinstance(transport.position_tracker, PositionTracker)
    assert isinstance(transport.execution_event_handler, ExecutionEventHandler)
    assert transport._feed is feed
    # callbacks registered on the feed
    assert any(cb.__func__ is asl.CtraderOrderTransport._on_order_filled
               for cb in feed._callbacks.get("on_order_filled", []))


# ---------------------------------------------------------------------------
# (c) rejected order -> status surfaced + on_order_rejected routed
# ---------------------------------------------------------------------------


def test_rejected_order_status_surfaced_and_routed(tmp_path):
    feed = FakeFeed(status=OrderStatus.REJECTED)
    journal = ajrn.JournalBus(tmp_path)
    rejected_results: list = []
    handler = ExecutionEventHandler(on_rejected=rejected_results.append)
    transport = asl.CtraderOrderTransport(
        feed=feed, journal_bus=journal, exec_handler=handler,
    )
    response = transport(_payload())
    order = feed.sent[0]
    assert response["status"] == "rejected"
    assert response["reason"] == "MARKET_CLOSED"
    assert response["order_id"] == order.order_id  # no position id on a reject

    handler.register_pending(order.order_id, client_order_id=order.order_id)
    message = SimpleNamespace(
        payloadType=2132,                    # ProtoOAOrderErrorEvent
        clientOrderId=order.order_id,
        errorCode="MARKET_CLOSED",
        description="market closed",
    )
    feed.trigger("on_order_rejected", order, message, "MARKET_CLOSED")

    assert rejected_results and rejected_results[0].status.name == "REJECTED"
    rejects = journal.read_rows(ajrn.REJECTIONS)
    assert rejects and rejects[-1]["gate"] == "broker_rejection"
    assert rejects[-1]["kind"] == "broker_rejection"
    assert rejects[-1]["strategy_id"] == "s1"
    assert rejects[-1]["symbol"] == "EURUSD"


def test_cancelled_callback_routes_handler_and_journal(tmp_path):
    feed = FakeFeed(status=OrderStatus.CANCELLED)
    journal = ajrn.JournalBus(tmp_path)
    transport = asl.CtraderOrderTransport(feed=feed, journal_bus=journal)
    transport(_payload())
    order = feed.sent[0]
    order.reason = "order_cancelled"
    message = SimpleNamespace(payloadType=2126, executionType=5,
                              order=SimpleNamespace(clientOrderId=order.order_id))
    feed.trigger("on_order_cancelled", order, message)
    rejects = journal.read_rows(ajrn.REJECTIONS)
    assert rejects and rejects[-1]["gate"] == "broker_cancelled"
    assert rejects[-1]["kind"] == "broker_cancellation"


# ---------------------------------------------------------------------------
# (d) close_position passthrough incl. symbol_id resolution
# ---------------------------------------------------------------------------


def test_close_position_passthrough_resolves_symbol():
    feed = FakeFeed()
    transport = asl.CtraderOrderTransport(feed=feed)
    assert transport.close_position(9001, lots=0.01, symbol="EURUSD") is True
    assert feed.closes == [(9001, 0.01, 1)]
    with pytest.raises(ValueError):
        transport.close_position(9001, lots=0.01, symbol="UNKNOWN")


# ---------------------------------------------------------------------------
# (e) registry resolution order + verbatim GatewayError
# ---------------------------------------------------------------------------


def test_gateway_error_verbatim_when_no_transport_anywhere(tmp_path):
    gateway, risk, journal, _ = _wired(tmp_path, transport=None)
    with pytest.raises(aegw.GatewayError) as excinfo:
        gateway.submit(_req(), now=NOW)
    assert "no order transport" in str(excinfo.value)
    assert str(excinfo.value) == _UNWIRED_MESSAGE, "message must stay verbatim"
    assert journal.read_rows(ajrn.ORDERS) == []
    assert risk.caps_usage(now=NOW)["trades_used_today"] == 0


def test_registry_source_resolved_once_and_cached(tmp_path):
    feed = FakeFeed()
    transport = asl.CtraderOrderTransport(feed=feed)
    calls = {"n": 0}

    def source():
        calls["n"] += 1
        return transport

    aegw.register_transport_source(source)
    gateway, _, journal, _ = _wired(tmp_path, transport=None)
    assert gateway.submit(_req(strategy_id="s1"), now=NOW)["submitted"] is True
    assert gateway.submit(_req(strategy_id="s2"), now=NOW)["submitted"] is True
    assert len(feed.sent) == 2
    assert calls["n"] == 1, "registry source must resolve exactly ONCE (cached)"
    refs = [r["order_ref"] for r in journal.read_rows(ajrn.ORDERS)]
    assert refs == [str(feed.sent[0].position_id), str(feed.sent[1].position_id)]


def test_injected_transport_wins_over_registry(tmp_path):
    reg_feed, inj_feed = FakeFeed(), FakeFeed()
    aegw.register_transport_source(lambda: asl.CtraderOrderTransport(feed=reg_feed))
    gateway, _, _, _ = _wired(
        tmp_path, transport=asl.CtraderOrderTransport(feed=inj_feed)
    )
    assert gateway.submit(_req(), now=NOW)["submitted"] is True
    assert len(inj_feed.sent) == 1
    assert reg_feed.sent == []


# ---------------------------------------------------------------------------
# (f) mock path: composes nothing, registers nothing
# ---------------------------------------------------------------------------


def test_mock_path_composes_and_registers_nothing(tmp_path):
    cfg = SimpleNamespace(account_id=ACCT_SLOT_A, mode="mock")
    layer = asl.build_session_layer(cfg, mock=True)
    assert isinstance(layer, asl.MockSessionLayer)
    handle = layer.acquire_session()
    assert handle.session_state == "mock"
    assert handle.order_transport is None
    assert asl.compose_session_transport(handle) is None
    # NOTHING registered: an un-injected gateway still fails loudly.
    gateway, _, _, _ = _wired(tmp_path, transport=None)
    with pytest.raises(aegw.GatewayError, match="no order transport"):
        gateway.submit(_req(), now=NOW)


def test_paper_local_composes_nothing():
    handle = asl.SessionHandle(session_state="paper-local", feed=None)
    assert asl.compose_session_transport(handle) is None


# ---------------------------------------------------------------------------
# (g) real-path composition: SessionLayer -> handle.order_transport -> EG
# ---------------------------------------------------------------------------


def test_real_path_composes_transport_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv(asl.CREDENTIAL_ROOT_ENV, str(tmp_path))
    cfg = SimpleNamespace(
        account_id=ACCT_SLOT_A, mode="demo", host="demo.ctraderapi.com",
        port=5035, symbols=("EURUSD",),
    )
    feed = _bootable(FakeFeed())
    layer = asl.SessionLayer(
        cfg,
        store_factory=lambda: SimpleNamespace(get=lambda: _creds()),
        lifecycle_factory=lambda store: SimpleNamespace(ensure_valid=lambda: "tok"),
        feed_factory=lambda **kwargs: feed,
        connection_manager_factory=lambda: SimpleNamespace(
            register=lambda *a: None, stop=lambda: None
        ),
    )
    handle = layer.acquire_session()
    assert handle.session_state == "acquired"
    assert isinstance(handle.order_transport, asl.CtraderOrderTransport)

    # EG resolves the composed transport end-to-end (no injected transport).
    journal_dir = tmp_path / "jr"
    journal = ajrn.JournalBus(journal_dir)
    kill = akill.KillSwitch(journal_dir / "kill_state.json", journal=journal)
    kill.load(now=NOW)
    risk = arisk.RiskAuthority(
        initial_balance=10_000.0, kill_switch=kill, journal=journal,
        positions_provider=lambda: 0, now=NOW,
    )
    gateway = aegw.ExecutionGateway(risk=risk, journal=journal)
    result = gateway.submit(_req(strategy_id="kz-eurusd"), now=NOW)
    assert result["submitted"] is True
    assert len(feed.sent) == 1
    assert result["journal_row"]["order_ref"] == str(feed.sent[0].position_id)
    layer.shutdown(handle)


def test_real_path_composition_failure_is_transient(tmp_path, monkeypatch):
    """A real session whose transport cannot compose is a loud wiring fault
    (TransientSessionError — exit-3/backoff class, never a silent session)."""
    monkeypatch.setenv(asl.CREDENTIAL_ROOT_ENV, str(tmp_path))
    cfg = SimpleNamespace(
        account_id=ACCT_SLOT_A, mode="demo", host="demo.ctraderapi.com",
        port=5035, symbols=("EURUSD",),
    )
    feed = _bootable(FakeFeed())

    def broken_register(event_name, fn):
        raise RuntimeError("callback wiring broken")

    feed.register_callback = broken_register
    layer = asl.SessionLayer(
        cfg,
        store_factory=lambda: SimpleNamespace(get=lambda: _creds()),
        lifecycle_factory=lambda store: SimpleNamespace(ensure_valid=lambda: "tok"),
        feed_factory=lambda **kwargs: feed,
        connection_manager_factory=lambda: SimpleNamespace(
            register=lambda *a: None, stop=lambda: None
        ),
    )
    with pytest.raises(
        asl.TransientSessionError, match="order transport composition failed"
    ):
        layer.acquire_session()
