"""Producer-consumer tick schema pin (card afbe0697 D3, integration).

SEV-1 context: card-49ede470 changed the broker tick payload to the
mid-less shape ``{"symbol","ts","bid","ask"}`` while the consumer
(``_BrokerTick`` → ``MarketHub``) still expected a mid — live bars died on
all 6 symbols (63,324 sticky TypeErrors, card afbe0697).

This pin welds the two sides together IN ONE PROCESS:

* producer side: ``ctrader_broker.session_feed.SessionFeedSource`` is the
  canonical mid-less producer — driven here through its REAL
  ``_on_spot_message`` path with a genuine ``ProtoOASpotEvent`` protobuf
  envelope (no network, no credentials);
* consumer side: ``storage.market_duckdb_writer._BrokerTick`` + a real
  ``MarketHub`` must turn that exact payload into bars with ZERO errors.

If the producer shape changes (keys added/renamed, mid appears, ts unit
changes) the pin fails and forces a consumer-side review — the exact gap
that killed live bars must never reopen silently.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_SRC = str(Path(__file__).resolve().parents[2] / "src" / "forex_bot")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import ProtoMessage
from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOASpotEvent
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import PROTO_OA_SPOT_EVENT

import ame_market_hub as amh
from ctrader_broker.session_feed import SessionFeedSource
from storage.market_duckdb_writer import _BrokerTick


def _spot_event_envelope(
    symbol_id: int = 1,
    bid: int = 110000,
    ask: int = 110005,
    ts_ms: int = 1762160400000,
) -> ProtoMessage:
    """Genuine PROTO_OA_SPOT_EVENT wire message (raw 5-decimal prices)."""
    spot = ProtoOASpotEvent(
        ctidTraderAccountId=1,
        symbolId=symbol_id,
        bid=bid,
        ask=ask,
        timestamp=ts_ms,
    )
    return ProtoMessage(
        payloadType=int(PROTO_OA_SPOT_EVENT), payload=spot.SerializeToString()
    )


def _stub_producer() -> tuple[SessionFeedSource, list[dict]]:
    """SessionFeedSource via __new__ (no session, no network) with the
    tick-callback seam captured."""
    feed = SessionFeedSource.__new__(SessionFeedSource)
    feed._symbol_ids = {1: "EURUSD"}
    emitted: list[dict] = []
    feed._tick_cb = emitted.append
    feed._hub = amh.MarketHub()  # the producer's own direct hub; unused here
    return feed, emitted


def test_producer_emits_exact_mid_less_schema():
    """PIN: the producer's tick payload keys are EXACTLY
    {"symbol","ts","bid","ask"} — mid-less. A shape change here must fail
    this pin and force a consumer review (the afbe0697 incident shape)."""
    feed, emitted = _stub_producer()
    feed._on_spot_message(_spot_event_envelope())
    assert len(emitted) == 1, "spot event must emit exactly one tick payload"
    payload = emitted[0]
    assert set(payload.keys()) == {"symbol", "ts", "bid", "ask"}, (
        f"producer tick schema drifted: {sorted(payload.keys())}"
    )
    assert payload["symbol"] == "EURUSD"
    assert payload["ts"] == datetime(2025, 11, 3, 9, 0, tzinfo=timezone.utc)
    assert payload["bid"] == pytest.approx(1.1)
    assert payload["ask"] == pytest.approx(1.10005)


def test_mid_less_producer_payload_builds_bars_with_zero_errors():
    """THE SEV-1 regression: the producer's real payload, fed through the
    consumer seam (_BrokerTick → MarketHub), must produce a closed bar with
    ZERO hub errors. Pre-fix this exact flow seeded poisoned bars and
    raised max(None, None) TypeError on every tick."""
    feed, emitted = _stub_producer()
    feed._on_spot_message(_spot_event_envelope(ts_ms=1762160400000))
    payload = emitted[0]

    hub = amh.MarketHub()
    hub.attach_symbol("EURUSD", (15,))
    tick = _BrokerTick(payload)
    assert tick.mid is not None, "consumer must derive mid from bid/ask"

    t0 = tick.timestamp
    completed_first = hub.ingest_tick(tick, payload["symbol"].upper())
    assert completed_first == [], "first tick only forms a bar"
    # Next period — rolls the first bar.
    tick2 = _BrokerTick({**payload, "ts": t0 + timedelta(minutes=15)})
    completed = hub.ingest_tick(tick2, payload["symbol"].upper())
    assert completed == ["EURUSD:15"], "mid-less payload must close a bar"

    stats = hub.stats()
    assert stats["symbols"]["EURUSD"]["ticks"] == 2
    assert stats["symbols"]["EURUSD"]["errors"] == 0, (
        "the incident flow must run with zero contained errors"
    )
    assert stats["bar_counts"]["EURUSD:15"] == 1
    bar = hub._builder.get_bars("EURUSD", 15)[0]
    assert bar["open"] == pytest.approx((1.1 + 1.10005) / 2)
    assert bar["close"] == pytest.approx((1.1 + 1.10005) / 2)


def test_consumer_rejects_price_less_payload_via_hub_malformed_path():
    """Contract preserved: a payload missing bid/ask/mid (broken producer
    or corrupt event) leaves mid None and is rejected LOUD by the hub's
    malformed-tick counter — never a silent zero-price tick."""
    hub = amh.MarketHub()
    hub.attach_symbol("EURUSD", (15,))
    tick = _BrokerTick({"symbol": "EURUSD", "ts": 1762160400})
    assert tick.mid is None
    completed = hub.ingest_tick(tick, "EURUSD")
    assert completed == []
    stats = hub.stats()
    assert stats["symbols"]["EURUSD"]["errors"] == 1
    assert stats["bar_counts"]["EURUSD:15"] == 0
