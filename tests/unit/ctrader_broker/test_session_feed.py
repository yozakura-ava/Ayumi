"""Card 49ede470 — SessionFeedSource unit tests (scoped, no network/reactor).

Covers: config defaults, duck-typed CB2 surface, symbol resolution, spot
decode (5-decimal rule), tick/bar fanout, attach containment, and reconnect
re-attach.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from ctrader_broker.config import BrokerConfig
from ctrader_broker.session_feed import SessionFeedSource

# ── Fakes ──────────────────────────────────────────────────────────────────


class FakeSymbolsPayload:
    def __init__(self, pairs):
        self.symbol = [SimpleNamespace(symbolId=i, symbolName=n) for i, n in pairs]


class FakeSpotPayload:
    def __init__(self, symbol_id, bid, ask, ts_ms):
        self.symbolId = symbol_id
        self.bid = bid
        self.ask = ask
        self.timestamp = ts_ms


class FakeSession:
    """Duck-typed cTraderSession for feed attach tests.

    ``send`` (SymbolsListReq) is answered from ``symbol_pairs``; spot events
    are delivered by calling the registered PROTO_OA_SPOT_EVENT handler with
    a FakeSpotPayload directly.
    """

    def __init__(self, symbol_pairs):
        self.symbol_pairs = symbol_pairs
        self.handlers: dict[int, list] = {}
        self.subscriptions: list[list[int]] = []

    def register_message_handler(self, payload_type, handler):
        self.handlers.setdefault(payload_type, []).append(handler)

    def send(self, req, client_msg_id, timeout=30):
        assert client_msg_id == "symbols_list_feed_source"
        return SimpleNamespace(_fake="res")

    def subscribe_market_data(self, symbol_ids):
        self.subscriptions.append(list(symbol_ids))
        return True


def _patch_extract(monkeypatch, session):
    """Route Protobuf.extract: SymbolsListRes reply → symbol payload;
    spot payloads pass through untouched."""
    import ctrader_broker.session_feed as sf

    def fake_extract(message):
        if getattr(message, "_fake", None) == "res":
            return FakeSymbolsPayload(session.symbol_pairs)
        return message

    monkeypatch.setattr(sf.Protobuf, "extract", staticmethod(fake_extract))


# ── Config defaults ────────────────────────────────────────────────────────


def test_broker_config_feed_defaults_match_live_writer():
    cfg = BrokerConfig()
    assert cfg.feed_symbols == (
        "EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "BTCUSD", "ETHUSD",
    )
    assert cfg.feed_timeframes == (15, 30, 60)


def test_session_feed_source_rejects_empty_config():
    with pytest.raises(ValueError):
        SessionFeedSource([], [15])
    with pytest.raises(ValueError):
        SessionFeedSource(["EURUSD"], [])
    with pytest.raises(ValueError):
        SessionFeedSource(["EURUSD"], [0])


# ── Duck-typed CB2 surface ─────────────────────────────────────────────────


def test_owner_wire_feed_source_binds_emitters():
    """_wire_feed_source must bind emit_tick/emit_bar onto the source."""
    from ctrader_broker.session_owner import BrokerSessionOwner

    src = SessionFeedSource(["EURUSD"], [15])
    owner = BrokerSessionOwner(
        BrokerConfig(),
        session_factory=lambda: None,
        credential_store=SimpleNamespace(get=lambda: SimpleNamespace(account_id=1)),
        token_lifecycle=SimpleNamespace(),
        feed_source=src,
    )
    owner._hub = None  # hub binding happens in run_broker; emit_* guard on None
    owner._wire_feed_source()
    assert src._tick_cb == owner.emit_tick
    assert src._bar_cb == owner.emit_bar


# ── Attach + symbol resolution ─────────────────────────────────────────────


def test_attach_resolves_and_subscribes(monkeypatch):
    import ctrader_broker.session_feed as sf

    session = FakeSession([(1, "EURUSD"), (3, "USDJPY"), (9, "NZDCAD")])
    src = SessionFeedSource(["eurusd", "USDJPY"], [15, 30])
    _patch_extract(monkeypatch, session)

    assert src.attach(session, 42) is True
    # Handler registered for PROTO_OA_SPOT_EVENT.
    assert sf.PROTO_OA_SPOT_EVENT in session.handlers
    # Subscribe used the resolved ids only (NZDCAD excluded, name case-normalized).
    assert session.subscriptions == [[1, 3]]
    assert src._symbol_ids == {1: "EURUSD", 3: "USDJPY"}
    # Card 003367a8 accessor: symbol-attach verification uses this set.
    assert src.subscribed_symbol_names() == ["EURUSD", "USDJPY"]


def test_attach_missing_symbol_is_loud_but_partial(monkeypatch):
    import ctrader_broker.session_feed as sf

    session = FakeSession([(1, "EURUSD")])
    src = SessionFeedSource(["EURUSD", "GBPUSD"], [15])
    _patch_extract(monkeypatch, session)
    assert src.attach(session, 42) is True
    assert session.subscriptions == [[1]]  # partial subscribe, loud log


def test_attach_symbols_list_unusable_returns_false(monkeypatch):
    import ctrader_broker.session_feed as sf

    session = FakeSession([(1, "EURUSD")])
    src = SessionFeedSource(["EURUSD"], [15])
    monkeypatch.setattr(sf.Protobuf, "extract", staticmethod(lambda m: None))
    assert src.attach(session, 42) is False
    assert session.subscriptions == []


def test_subscribe_market_data_false_propagates(monkeypatch):
    import ctrader_broker.session_feed as sf

    session = FakeSession([(1, "EURUSD")])
    session.subscribe_market_data = lambda ids: False
    src = SessionFeedSource(["EURUSD"], [15])
    _patch_extract(monkeypatch, session)
    assert src.attach(session, 42) is False
    # Rin F1 fail-closed: failed attach must not leave names observable.
    assert src.subscribed_symbol_names() == []
    assert src.subscribed_symbol_ids == []


def _make_owner(feed_source):
    from ctrader_broker.session_owner import BrokerSessionOwner

    return BrokerSessionOwner(
        BrokerConfig(),
        session_factory=lambda: None,
        credential_store=SimpleNamespace(get=lambda: SimpleNamespace(account_id=1)),
        token_lifecycle=SimpleNamespace(),
        hub=SimpleNamespace(),
        feed_source=feed_source,
    )


def test_failed_attach_refuses_subscribe_feed(monkeypatch):
    """Rin F1: subscribe-false attach → accessor empty → verify refuses loud."""
    from ctrader_broker.errors import BrokerBadRequestError

    session = FakeSession([(1, "EURUSD")])
    session.subscribe_market_data = lambda ids: False
    src = SessionFeedSource(["EURUSD"], [15])
    _patch_extract(monkeypatch, session)
    assert src.attach(session, 42) is False
    assert src.subscribed_symbol_names() == []
    with pytest.raises(BrokerBadRequestError):
        _make_owner(src)._verify_symbols_attach(["EURUSD"])


def test_failed_reattach_clears_stale_symbol_map(monkeypatch):
    """Rin F1 stale-map hazard: prior session's ids/names must not survive a
    failed attach on a fresh session (e.g. SymbolsListReq failure)."""
    import ctrader_broker.session_feed as sf

    src = SessionFeedSource(["EURUSD"], [15])
    s1, s2 = FakeSession([(1, "EURUSD")]), FakeSession([(1, "EURUSD")])
    _patch_extract(monkeypatch, s1)
    assert src.attach(s1, 42) is True
    assert src.subscribed_symbol_names() == ["EURUSD"]
    # Fresh session whose SymbolsListRes is unusable.
    monkeypatch.setattr(sf.Protobuf, "extract", staticmethod(lambda m: None))
    assert src.attach(s2, 42) is False
    assert src.subscribed_symbol_names() == []
    assert src._symbol_ids == {}
    assert src.subscribed_symbol_ids == []


# ── Spot decode → tick + bar fanout ────────────────────────────────────────


def test_spot_event_emits_tick_and_closed_bar(monkeypatch):
    import ctrader_broker.session_feed as sf

    src = SessionFeedSource(["EURUSD"], [15])
    ticks: list = []
    bars: list = []
    src.on_tick(ticks.append)
    src.on_bar_closed(lambda k, b: bars.append((k, b)))
    session = FakeSession([(1, "EURUSD")])
    _patch_extract(monkeypatch, session)
    src.attach(session, 42)

    handler = session.handlers[sf.PROTO_OA_SPOT_EVENT][0]
    # Raw 5-decimal prices: 1.10000 → 110000; 1.10010 → 110010.
    ts_ms = int(datetime(2026, 11, 18, 20, 0, 30, tzinfo=timezone.utc).timestamp() * 1000)
    handler(FakeSpotPayload(1, 110000, 110010, ts_ms))

    assert len(ticks) == 1
    t = ticks[0]
    assert t["symbol"] == "EURUSD"
    assert t["bid"] == pytest.approx(1.1)
    assert t["ask"] == pytest.approx(1.1001)
    assert t["ts"].tzinfo is not None
    assert bars == []  # first M15 bar still forming

    # A tick in the next M15 period closes the first bar.
    handler(FakeSpotPayload(1, 110000, 110020, ts_ms + 16 * 60 * 1000))
    assert len(bars) == 1
    key, bar = bars[0]
    assert key == "EURUSD:M15"
    assert bar["symbol"] == "EURUSD"
    assert bar["open"] == pytest.approx(1.10005)  # mid of first tick
    assert bar["high"] == pytest.approx(1.1001)
    assert bar["low"] == pytest.approx(1.1)
    assert bar["close"] == pytest.approx(1.10005)


def test_spot_event_rejects_bad_quotes_and_unknown_symbols(monkeypatch):
    import ctrader_broker.session_feed as sf

    src = SessionFeedSource(["EURUSD"], [15])
    ticks: list = []
    src.on_tick(ticks.append)
    session = FakeSession([(1, "EURUSD")])
    _patch_extract(monkeypatch, session)
    src.attach(session, 42)
    handler = session.handlers[sf.PROTO_OA_SPOT_EVENT][0]

    ts_ms = int(datetime(2026, 11, 18, 20, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    handler(FakeSpotPayload(1, 0, 0, ts_ms))            # both zero → drop
    handler(FakeSpotPayload(1, 110010, 110000, ts_ms))  # inverted → drop
    handler(FakeSpotPayload(99, 110000, 110010, ts_ms))  # unsubscribed symbol → drop
    assert ticks == []


# ── Symbol-attach verification integration ──────────────────────────


def test_owner_verify_symbols_attach_uses_feed_source_set(monkeypatch):
    """subscribe-feed attach verification now has a live set to check."""
    from ctrader_broker.errors import BrokerBadRequestError
    from ctrader_broker.session_owner import BrokerSessionOwner

    src = SessionFeedSource(["EURUSD"], [15])
    owner = BrokerSessionOwner(
        BrokerConfig(),
        session_factory=lambda: None,
        credential_store=SimpleNamespace(get=lambda: SimpleNamespace(account_id=1)),
        token_lifecycle=SimpleNamespace(),
        hub=SimpleNamespace(),
        feed_source=src,
    )
    src._symbol_ids = {1: "EURUSD"}
    assert owner._verify_symbols_attach(["EURUSD"]) is None
    with pytest.raises(BrokerBadRequestError):
        owner._verify_symbols_attach(["GBPUSD"])


# ── Reconnect re-attach ────────────────────────────────────────────────────


def test_reattach_on_fresh_session(monkeypatch):
    import ctrader_broker.session_feed as sf

    src = SessionFeedSource(["EURUSD"], [15])
    s1, s2 = FakeSession([(1, "EURUSD")]), FakeSession([(1, "EURUSD")])
    _patch_extract(monkeypatch, s1)
    assert src.attach(s1, 42) is True
    _patch_extract(monkeypatch, s2)
    assert src.attach(s2, 42) is True
    # New session carries the handler (drop replaces the session object).
    assert sf.PROTO_OA_SPOT_EVENT in s2.handlers
    assert src.attached_session is s2


# ── Owner attach hook containment ──────────────────────────────────────────


def test_owner_attach_feed_source_contained_on_raise():
    """A raising feed source must not kill the connect path."""
    from ctrader_broker.session_owner import BrokerSessionOwner

    class ExplodingSource:
        def attach(self, session, account_id):
            raise RuntimeError("boom")

    owner = BrokerSessionOwner(
        BrokerConfig(),
        session_factory=lambda: None,
        credential_store=SimpleNamespace(get=lambda: SimpleNamespace(account_id=1)),
        token_lifecycle=SimpleNamespace(),
        feed_source=ExplodingSource(),
    )
    owner._session = SimpleNamespace()
    owner._attach_feed_source()  # must not raise


def test_owner_attach_feed_source_reports_failure():
    from ctrader_broker.session_owner import BrokerSessionOwner

    src = SessionFeedSource(["EURUSD"], [15])
    session = FakeSession([])  # resolves nothing → attach returns False
    owner = BrokerSessionOwner(
        BrokerConfig(),
        session_factory=lambda: None,
        credential_store=SimpleNamespace(get=lambda: SimpleNamespace(account_id=1)),
        token_lifecycle=SimpleNamespace(),
        feed_source=src,
    )
    owner._session = session
    owner._attach_feed_source()  # loud log, no raise
