"""AME F5 feed-wiring regression tests (card 41fa0210-e655).

Live defect (Stage-2 window boot 2026-11-04 19:25Z, node ava-worker-local):
the real OpenApiSpotFeed emits symbol_id-only ``LegacyTick`` objects
(``Tick = LegacyTick`` alias, constructed without any symbol name), so
every live tick hit the F5 symbol-less rejection in
``ame_engine._wire_feed_to_hub`` and the engine ran inert (ticks=0 bars=0).

Fix under test: the feed attaches its normalized subscription-symbol name
ON the tick in ``_handle_spot_event`` — upstream of the F5 guard — so the
symbol rides the tick into bar production. The guard must stay intact: a
tick that still reaches it without a usable ``.symbol`` is rejected loudly.

SESSION GATE: no network, no real credentials. The feed instance is built
via ``__new__`` with stubbed state (tests/unit/ctrader precedent); the
wiring tests ride the _FakeFeed seam pattern from tests/test_ame_boot.py.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from types import SimpleNamespace

import ame_engine as ame
import ame_market_hub as amh
from adapters.ctrader.market_data_feed import LegacyTick
from adapters.ctrader.open_api_spot_feed import OpenApiSpotFeed


class _FakeFeed:
    """Minimal feed seam exercising the engine's tick wiring (F5)."""

    def __init__(self):
        self._callback = None

    def on_tick(self, callback):
        self._callback = callback

    def emit(self, tick):
        self._callback(tick)


def _stub_spot_feed(symbol_id: int = 1, name: str = "EURUSD", digits: int = 5):
    """OpenApiSpotFeed via __new__ (no network / no __init__), state stubbed
    for the _handle_spot_event tick path only."""
    feed = OpenApiSpotFeed.__new__(OpenApiSpotFeed)
    feed._symbol_digits = {symbol_id: digits}
    feed._id_to_name = {symbol_id: name}
    feed._ticks = {}
    feed._ticks_by_id = {}
    feed._tick_counts = {}
    feed._tick_callbacks = []
    feed._lock = threading.Lock()
    feed._last_tick_recv_monotonic = 0.0
    return feed


def _spot_message(symbol_id: int = 1) -> SimpleNamespace:
    """ProtoOASpotEvent-shaped message: raw 5-decimal prices, ms timestamp."""
    return SimpleNamespace(
        symbolId=symbol_id, bid=110000, ask=110005, timestamp=1762160400000
    )


# ---------------------------------------------------------------------------
# Live-defect regression: the feed must attach .symbol ON the emitted tick
# ---------------------------------------------------------------------------


def test_spot_feed_attaches_subscription_symbol_to_emitted_tick():
    """Live defect (card 41fa0210): _handle_spot_event emitted LegacyTick
    with only symbol_id — the F5 wiring guard saw every live tick as
    symbol-less. The feed must attach its normalized symbol ON the tick
    before fan-out."""
    feed = _stub_spot_feed(symbol_id=1, name="EURUSD")
    received: list = []
    feed.on_tick(received.append)

    feed._handle_spot_event(_spot_message(symbol_id=1))

    assert len(received) == 1
    tick = received[0]
    assert isinstance(tick, LegacyTick)
    assert getattr(tick, "symbol", None) == "EURUSD", (
        "feed must attach the normalized subscription symbol ON the tick "
        "(upstream of the AME F5 guard)"
    )


# ---------------------------------------------------------------------------
# F5 wiring: fixed-feed shape flows to bars; pre-fix shape still rejected loud
# ---------------------------------------------------------------------------


def test_wiring_symbol_bearing_legacy_tick_produces_bar():
    """F5 wiring, fixed-feed shape: a LegacyTick carrying .symbol — exactly
    what OpenApiSpotFeed now emits — flows through _wire_feed_to_hub into a
    real MarketHub and produces a bar."""
    hub = amh.MarketHub()
    hub.attach_symbol("EURUSD", (5,))
    feed = _FakeFeed()
    ame._wire_feed_to_hub(feed, hub)
    bars: list = []
    hub.register_bar_callback(lambda key, bar: bars.append((key, bar)))

    t0 = LegacyTick(symbol_id=1, bid=1.1000, ask=1.1002,
                    timestamp=datetime(2026, 11, 3, 14, 4, 59, tzinfo=timezone.utc))
    t0.symbol = "EURUSD"
    t1 = LegacyTick(symbol_id=1, bid=1.1001, ask=1.1003,
                    timestamp=datetime(2026, 11, 3, 14, 5, 1, tzinfo=timezone.utc))
    t1.symbol = "EURUSD"
    feed.emit(t0)
    feed.emit(t1)

    stats = hub.stats()
    assert stats["symbols"]["EURUSD"]["ticks"] == 2
    assert stats["bar_counts"].get("EURUSD:5", 0) >= 1
    assert bars, "symbol-bearing tick must reach bar production"
    assert bars[0][0] == "EURUSD:5"
    assert stats["total_errors"] == 0


def test_wiring_symbol_less_legacy_tick_still_rejected_loud(caplog):
    """F5 guard preserved: a LegacyTick WITHOUT .symbol (the pre-fix live
    shape) is still rejected loudly by the wiring — zero ticks, zero bars,
    loud error naming the tick type — never a silent zero-bar drop."""
    caplog.set_level(logging.ERROR)
    hub = amh.MarketHub()
    hub.attach_symbol("EURUSD", (5,))
    feed = _FakeFeed()
    ame._wire_feed_to_hub(feed, hub)

    legacy = LegacyTick(symbol_id=1, bid=1.1000, ask=1.1002,
                        timestamp=datetime(2026, 11, 3, 14, 0, 1, tzinfo=timezone.utc))
    feed.emit(legacy)

    stats = hub.stats()
    assert stats["symbols"]["EURUSD"]["ticks"] == 0
    assert stats["total_bars"] == 0
    assert stats["total_errors"] == 0  # the GUARD rejects, upstream of the hub
    loud = [r for r in caplog.records if "symbol-less tick" in r.getMessage()]
    assert loud, "F5: symbol-less tick must log a loud error, not drop silently"
    assert "LegacyTick" in loud[0].getMessage()
