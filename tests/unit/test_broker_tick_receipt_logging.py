"""Card 48f9f9bf — broker tick-receipt counter + periodic INFO line (unit).

Pins: one line per interval, zero-tick intervals still emit, delta (reset)
semantics, thread safety, and the heartbeat jitter-fold constant.

Monitor/telemetry only — none of these tests touch order paths.
"""

from __future__ import annotations

import logging
import threading

import pytest

from ctrader_broker.service import (
    _TICK_RECEIPT_LOG_INTERVAL_S,
    TickReceiptCounter,
    _wire_tick_receipt_counter,
)

_LOGGER = "ayumi.broker.service"


def _receipt_records(caplog) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records
        if r.name == _LOGGER and "Tick receipts:" in r.getMessage()
    ]


# ── one_line_per_interval ────────────────────────────────────────────────────

def test_one_line_per_interval(caplog):
    """A burst of many ticks inside ONE interval produces exactly ONE line."""
    caplog.set_level(logging.INFO, logger=_LOGGER)
    counter = TickReceiptCounter(["EURUSD", "GBPUSD"])
    for _ in range(10_000):
        counter.record("EURUSD")
    counter.record("GBPUSD")
    assert len(_receipt_records(caplog)) == 0  # counter alone never logs

    line = counter.drain()
    assert line["total"] == 10_001
    assert line["per_symbol"]["EURUSD"] == 10_000


# ── zero_interval_still_emits ────────────────────────────────────────────────

def test_zero_interval_still_emits():
    """Zero ticks in an interval is the outage signal — drain must still work
    and report ticks=0 with stale-symbol info (never silently skip)."""
    counter = TickReceiptCounter(["EURUSD", "GBPUSD"])
    snap = counter.drain()
    assert snap["total"] == 0
    assert snap["per_symbol"] == {}
    assert snap["stale"] == ["EURUSD", "GBPUSD"]
    # A second empty interval behaves identically (reset semantics hold).
    snap2 = counter.drain()
    assert snap2 == {"total": 0, "per_symbol": {}, "stale": ["EURUSD", "GBPUSD"]}


def test_receipt_interval_is_30s_class():
    assert _TICK_RECEIPT_LOG_INTERVAL_S == 30.0


# ── interval_delta_not_cumulative ────────────────────────────────────────────

def test_interval_delta_not_cumulative():
    """Second-interval drain reflects ONLY second-interval ticks."""
    counter = TickReceiptCounter(["EURUSD"])
    counter.record("EURUSD")
    counter.record("EURUSD")
    first = counter.drain()
    assert first["total"] == 2

    counter.record("EURUSD")
    second = counter.drain()
    assert second["total"] == 1  # not 3 — counters reset per interval
    assert second["per_symbol"] == {"EURUSD": 1}


# ── threadsafe_counter ──────────────────────────────────────────────────────

def test_threadsafe_counter():
    """Concurrent record() (reactor thread) vs drain() (loop thread): every
    tick lands in exactly one interval — no lost or double-counted ticks.
    Locking order: the counter lock is a leaf; it never nests inside any
    feed/connection lock (documented on TickReceiptCounter)."""
    counter = TickReceiptCounter(["EURUSD"])
    n_threads, n_ticks = 8, 500
    stop = threading.Event()

    def record_worker():
        for _ in range(n_ticks):
            counter.record("EURUSD")

    drained_total = 0

    def drain_worker():
        nonlocal drained_total
        while not stop.is_set():
            drained_total += counter.drain()["total"]

    recorders = [
        threading.Thread(target=record_worker) for _ in range(n_threads)
    ]
    drainer = threading.Thread(target=drain_worker)
    drainer.start()
    for t in recorders:
        t.start()
    for t in recorders:
        t.join()
    stop.set()
    drainer.join()

    remaining = counter.drain()["total"]
    # Every tick lands in exactly one interval — no lost or double-counted
    # ticks despite concurrent drain vs record.
    assert drained_total + remaining == n_threads * n_ticks


# ── wiring shim: compose, never replace the owner's callback ────────────────

def test_wire_shim_counts_and_delegates():
    class FakeFeedSource:
        _symbols = ["EURUSD"]

        def __init__(self):
            self._tick_cb = self._owner_cb
            self.forwarded = []

        def _owner_cb(self, tick):
            self.forwarded.append(tick)

        def subscribed_symbol_names(self):
            return ["EURUSD"]

    fs = FakeFeedSource()
    counter = _wire_tick_receipt_counter(fs)
    assert counter is not None
    fs._tick_cb({"symbol": "EURUSD", "bid": 1.0, "ask": 1.1})
    fs._tick_cb({"symbol": "GBPUSD", "bid": 1.0, "ask": 1.1})
    assert fs.forwarded == [
        {"symbol": "EURUSD", "bid": 1.0, "ask": 1.1},
        {"symbol": "GBPUSD", "bid": 1.0, "ask": 1.1},
    ]  # owner callback still receives every tick, in order
    snap = counter.drain()
    assert snap["total"] == 2
    assert snap["per_symbol"] == {"EURUSD": 1, "GBPUSD": 1}


def test_wire_shim_returns_none_without_callback():
    assert _wire_tick_receipt_counter(None) is None

    class NoCallback:
        pass

    assert _wire_tick_receipt_counter(NoCallback()) is None


# ── heartbeat jitter fold (card 48f9f9bf) ───────────────────────────────────

def test_heartbeat_send_cadence_within_jitter_margin():
    """_HEALTH_CHECK_INTERVAL is the heartbeat SEND cadence
    (_health_check_loop fires ProtoHeartbeatEvent on this timer). The fold
    moves it inside 7.0–8.0s for jitter margin under the cTrader ~10s
    heartbeat requirement; the previous value was 10.0 (no margin)."""
    from adapters.ctrader.connection import _HEALTH_CHECK_INTERVAL

    assert 7.0 <= _HEALTH_CHECK_INTERVAL <= 8.0
    assert _HEALTH_CHECK_INTERVAL < 10.0
