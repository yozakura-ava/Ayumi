"""Per-symbol consecutive-error circuit breaker in MarketHub (card afbe0697 D4).

SEV-1 context: card-49ede470 mid-less ticks poisoned BarBuilder via
``max(None, None)`` TypeError — 63,324 contained exceptions in one episode,
one PER TICK (sticky forming-bar poison).

Contract under test (D4):
* after N consecutive bar-builder exceptions the breaker OPENS for that
  symbol and logs exactly ONE summary;
* while open, that symbol's ticks are suppressed — counted, never logged;
* the breaker RE-ARMS at the next bar boundary of that symbol;
* a successful tick resets the consecutive streak;
* the breaker is per-symbol: other symbols keep evaluating (NFR-7).
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[2] / "src" / "forex_bot")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import ame_market_hub as amh

BASE = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)


def _good_tick(minute_offset: float = 0.0) -> SimpleNamespace:
    return SimpleNamespace(
        bid=1.1000,
        ask=1.1002,
        mid=1.1001,
        timestamp=BASE + timedelta(minutes=minute_offset),
    )


class _BuilderBoomTick:
    """Passes the hub's tick protocol (bid present, timestamp present) but
    explodes inside BarBuilder — a contained bar-builder exception."""

    def __init__(self, minute_offset: float = 0.0):
        self.bid = 1.1000
        self.ask = 1.1002
        self.timestamp = BASE + timedelta(minutes=minute_offset)

    @property
    def mid(self):
        raise RuntimeError("boom: bar-builder poison")


def _hub(threshold: int = 3) -> amh.MarketHub:
    hub = amh.MarketHub(breaker_threshold=threshold)
    hub.attach_symbol("EURUSD", (5,))
    return hub


def test_breaker_opens_after_n_consecutive_exceptions_with_one_summary(caplog):
    caplog.set_level(logging.ERROR)
    hub = _hub(threshold=3)
    for i in range(3):
        completed = hub.ingest_tick(_BuilderBoomTick(minute_offset=i), "EURUSD")
        assert completed == [], "contained exceptions must return no bars"
    stats = hub.stats()
    assert stats["symbols"]["EURUSD"]["errors"] == 3
    assert "EURUSD" in hub._breaker_open, (
        "3 consecutive bar-builder exceptions must open the breaker"
    )
    opens = [r for r in caplog.records if "circuit breaker OPEN" in r.getMessage()]
    assert len(opens) == 1, "exactly ONE summary for the whole episode"
    assert "EURUSD" in opens[0].getMessage()


def test_open_breaker_suppresses_ticks_quietly_but_counts_them(caplog):
    caplog.set_level(logging.ERROR)
    hub = _hub(threshold=3)
    for i in range(3):
        hub.ingest_tick(_BuilderBoomTick(minute_offset=i), "EURUSD")
    caplog.clear()
    for _ in range(5):  # same period — suppression, not re-arm
        completed = hub.ingest_tick(_BuilderBoomTick(minute_offset=2), "EURUSD")
        assert completed == []
    stats = hub.stats()
    assert stats["symbols"]["EURUSD"]["errors"] == 3, (
        "suppressed ticks are NOT new builder errors"
    )
    assert hub._suppressed_ticks["EURUSD"] == 5, "suppressed ticks must count"
    opens = [r for r in caplog.records if "circuit breaker OPEN" in r.getMessage()]
    assert opens == [], "while open: NO further per-tick logging (one summary)"


def test_breaker_rearms_at_next_bar_boundary(caplog):
    caplog.set_level(logging.WARNING)
    hub = _hub(threshold=3)
    for i in range(3):
        hub.ingest_tick(_BuilderBoomTick(minute_offset=i), "EURUSD")
    assert "EURUSD" in hub._breaker_open
    # Same-period good tick: still suppressed (no boundary yet).
    completed = hub.ingest_tick(_good_tick(minute_offset=2), "EURUSD")
    assert completed == [] and hub.stats()["symbols"]["EURUSD"]["ticks"] == 0
    # Next boundary (TF 5 → 10:05 > trip period 10:00): re-arm + process.
    completed = hub.ingest_tick(_good_tick(minute_offset=5), "EURUSD")
    assert "EURUSD" not in hub._breaker_open, "boundary must re-arm the breaker"
    assert completed == [], "re-arm tick only starts a fresh forming bar"
    assert hub.stats()["symbols"]["EURUSD"]["ticks"] == 1
    assert hub._suppressed_ticks.get("EURUSD") is None, "counters reset on re-arm"
    rearms = [
        r for r in caplog.records if "circuit breaker RE-ARMED" in r.getMessage()
    ]
    assert len(rearms) == 1
    assert "EURUSD" in rearms[0].getMessage()
    # Fresh start: a new streak is required to trip again.
    hub.ingest_tick(_BuilderBoomTick(minute_offset=6), "EURUSD")
    hub.ingest_tick(_BuilderBoomTick(minute_offset=7), "EURUSD")
    assert "EURUSD" not in hub._breaker_open


def test_successful_tick_resets_consecutive_streak():
    hub = _hub(threshold=3)
    hub.ingest_tick(_BuilderBoomTick(0), "EURUSD")
    hub.ingest_tick(_BuilderBoomTick(1), "EURUSD")
    hub.ingest_tick(_good_tick(2), "EURUSD")  # success breaks the streak
    hub.ingest_tick(_BuilderBoomTick(3), "EURUSD")
    hub.ingest_tick(_BuilderBoomTick(4), "EURUSD")
    assert "EURUSD" not in hub._breaker_open, (
        "never 3 CONSECUTIVE exceptions — no trip"
    )
    # The 3rd consecutive exception after the success does trip.
    hub.ingest_tick(_BuilderBoomTick(5), "EURUSD")
    assert "EURUSD" in hub._breaker_open


def test_breaker_is_per_symbol_others_keep_evaluating():
    hub = _hub(threshold=2)
    hub.attach_symbol("GBPUSD", (5,))
    hub.ingest_tick(_BuilderBoomTick(0), "EURUSD")
    hub.ingest_tick(_BuilderBoomTick(1), "EURUSD")
    assert "EURUSD" in hub._breaker_open
    # GBPUSD unaffected (NFR-7 containment).
    completed = hub.ingest_tick(_good_tick(0), "GBPUSD")
    assert completed == []
    stats = hub.stats()
    assert stats["symbols"]["GBPUSD"]["ticks"] == 1
    assert stats["symbols"]["GBPUSD"]["errors"] == 0
    # Suppressed EURUSD (same period) while GBPUSD still flows.
    assert hub.ingest_tick(_BuilderBoomTick(2), "EURUSD") == []
    assert stats["symbols"]["EURUSD"]["errors"] == 2


def test_mixed_tf_hub_rearms_each_symbol_at_its_own_boundary():
    """Card f645baab (afbe0697 LOW-1): in a mixed-TF hub the re-arm
    boundary is the SYMBOL's own finest TF, not the hub-global min.

    Symbol A attaches [15, 60]; symbol B attaches [5]. Both trip at the
    10:00 period. At minute 10:05 symbol B crosses its 5-min boundary and
    re-arms while symbol A (15-min boundary at 10:15) stays suppressed.
    Under the old hub-global-min behavior (min=5) BOTH would have re-armed
    at 10:05.
    """
    hub = amh.MarketHub(breaker_threshold=2)
    hub.attach_symbol("USDA", (15, 60))
    hub.attach_symbol("USDB", (5,))

    # Trip both breakers inside the 10:00 bar period.
    for offset in (0, 1):
        hub.ingest_tick(_BuilderBoomTick(minute_offset=offset), "USDA")
        hub.ingest_tick(_BuilderBoomTick(minute_offset=offset), "USDB")
    assert "USDA" in hub._breaker_open
    assert "USDB" in hub._breaker_open

    # Minute 10:05: B's 5-min boundary (10:05 > trip period 10:00) re-arms
    # B; A's finest TF is 15 so its boundary is still in the future.
    completed_b = hub.ingest_tick(_good_tick(minute_offset=5), "USDB")
    assert "USDB" not in hub._breaker_open, "B must re-arm at its own 5-min boundary"
    assert completed_b == []  # re-arm tick starts a fresh forming bar only
    assert hub.stats()["symbols"]["USDB"]["ticks"] == 1

    completed_a = hub.ingest_tick(_good_tick(minute_offset=5), "USDA")
    assert "USDA" in hub._breaker_open, (
        "A's 15-min boundary has not passed — must stay suppressed at 10:05"
    )
    assert completed_a == []
    assert hub.stats()["symbols"]["USDA"]["ticks"] == 0

    # Minute 10:15: A crosses its own 15-min boundary and re-arms.
    hub.ingest_tick(_good_tick(minute_offset=15), "USDA")
    assert "USDA" not in hub._breaker_open, "A must re-arm at its own 15-min boundary"
    assert hub.stats()["symbols"]["USDA"]["ticks"] == 1
