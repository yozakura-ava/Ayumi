"""Targeted tests for card 871b72b8 — CB3 collector (automatic gap_ledger drain).

Scope (HR5): the 871b72b8 delta only —
  * drain_cycle happy path: pending ledger rows drained via broker IPC
    fetch + engine write path; rows reach terminal statuses (exactly-once);
  * exactly-once: a second cycle over a fully covered ledger is a no-op
    (no re-fetch of terminal rows, no store delta);
  * lock contention: single-writer lock held → cycle exits transient (3),
    ZERO store access (AC2 — no contention with LiveWriter, ever);
  * broker transient: unavailable socket / session-down ping → exit 3,
    nothing written, rows stay honestly pending;
  * fetch-error isolation: one bad row doesn't stop the drain;
  * AYUMI_COLLECTOR env contract: refusing to run without the marker;
  * daemon loop backoff discipline (transient backoff, success reset,
    max-cycles stop).

Fully offline: DuckDB runs on tmp_path scratch files; the broker is a fake
IPC client (fetch_trendbars + ping + close, no socket). No live broker, no
live DB, no engine service, no cTrader session. Lock discipline is honored
in tests too: the fixture writer is CLOSED before each collector cycle
(the collector must only run in the lock-free window), and reopened for
assertions.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SRC = str(_REPO / "src" / "forex_bot")
_SCRIPTS = str(_REPO / "scripts")
for _p in (_SRC, _SCRIPTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cb3_collector  # noqa: E402
from cb3_collector import (  # noqa: E402
    EXIT_INTERNAL,
    EXIT_OK,
    EXIT_TRANSIENT,
    default_socket_path,
    drain_cycle,
    ipc_window_fetch,
    run,
)
from ctrader_broker.errors import BrokerUnavailableError  # noqa: E402
from storage.market_duckdb_writer import MarketDuckDbWriter  # noqa: E402

UTC = timezone.utc
BASE = int(datetime(2026, 11, 25, 21, 30, tzinfo=UTC).timestamp())
STEP = 300  # M5


def epoch(minutes: int) -> int:
    return BASE + minutes * 60


def make_bar(ts: int, price: float = 1.0) -> dict:
    return {"ts": ts, "open": price, "high": price + 0.5,
            "low": price - 0.5, "close": price + 0.1, "volume": 3.0}


def slots(start_ts: int, end_ts: int, step: int = STEP) -> list[int]:
    slot = start_ts if start_ts % step == 0 else start_ts + (step - start_ts % step)
    out = []
    while slot <= end_ts:
        out.append(slot)
        slot += step
    return out


def make_store(tmp_path: Path, ledger_gap: bool = True) -> Path:
    """Create a scratch store, optionally with one pending M5 gap row."""
    db = tmp_path / "scratch.duckdb"
    w = MarketDuckDbWriter(db, allow_stale=True)
    if ledger_gap:
        w.record_gap("EURUSD", "M5", epoch(0), epoch(9), reason="gap-detected")
    w.close()  # release the flock — the collector only runs lock-free
    return db


@contextlib.contextmanager
def open_writer(db: Path):
    w = MarketDuckDbWriter(db, allow_stale=True)
    try:
        yield w
    finally:
        w.close()


def full_bars() -> list[dict]:
    return [make_bar(ts) for ts in slots(epoch(0), epoch(9))]


class FakeBroker:
    """Fake broker IPC client: fetch-trendbars + ping + close, no socket."""

    def __init__(self, bars_by_key=None, fail_ping=False, session_down=False):
        self.bars_by_key = bars_by_key or {}
        self.fail_ping = fail_ping
        self.session_down = session_down
        self.fetch_calls: list[tuple] = []
        self.pings = 0
        self.closed = False

    def ping(self):
        self.pings += 1
        if self.fail_ping:
            raise BrokerUnavailableError("socket absent (fake)")
        return {"ok": True}

    def close(self):
        self.closed = True

    def fetch_trendbars(self, symbol, timeframe, start_ts, end_ts,
                        *, page_limit=500, timeout_s=None, max_pages=20):
        if self.session_down:
            raise BrokerUnavailableError("session down mid-drain (fake)")
        self.fetch_calls.append((symbol, timeframe, start_ts, end_ts))
        key = (symbol.upper(), timeframe.upper())
        bars = [b for b in self.bars_by_key.get(key, [])
                if start_ts <= b["ts"] <= end_ts]
        return {"symbol": symbol, "timeframe": timeframe,
                "start_ts": start_ts, "end_ts": end_ts,
                "bars": list(bars), "count": len(bars), "pages": 1,
                "as_of": None}


class _BoundFake:
    """Stands in for the constructed BrokerClient (captures the socket arg)."""

    def __init__(self, fake, socket):
        self.socket = socket
        self.ping = fake.ping
        self.close = fake.close
        self.fetch_trendbars = fake.fetch_trendbars


def run_cycle_with_broker(db: Path, broker: FakeBroker, monkeypatch,
                          socket=None):
    """Wire a FakeBroker in place of the real IPC client and run one cycle.

    The caller guarantees the store lock is FREE (writer closed).
    """
    seen: dict = {}
    fake_ctor = lambda sock, timeout_s=30.0: seen.setdefault(  # noqa: E731
        "client", _BoundFake(broker, sock))
    monkeypatch.setattr(cb3_collector, "BrokerClient", fake_ctor)
    code, report = drain_cycle(db, socket, 30.0, 500)
    return code, report, seen.get("client")


# ── happy path: pending rows drain to terminal via IPC + engine writer ──

def test_drain_resolves_pending_rows_via_ipc(tmp_path, monkeypatch):
    db = make_store(tmp_path)
    broker = FakeBroker({("EURUSD", "M5"): full_bars()})
    code, report, client = run_cycle_with_broker(db, broker, monkeypatch)

    assert code == EXIT_OK
    assert client.socket == default_socket_path()  # canonical IPC socket
    assert broker.closed is True  # IPC client released every cycle
    assert report["pending_rows"] == 1
    drain = report["drain"]
    assert drain["examined"] == 1
    assert drain["resolved"] == 1
    with open_writer(db) as w:
        rows = w._conn.execute(
            "SELECT timestamp_utc, source FROM bars WHERE symbol='EURUSD' "
            "AND timeframe='M5' ORDER BY timestamp_utc"
        ).fetchall()
    assert [r[0] for r in rows] == slots(epoch(0), epoch(9))
    assert {r[1] for r in rows} == {"backfill"}  # native tag-at-write


def test_exactly_once_second_cycle_is_noop(tmp_path, monkeypatch):
    db = make_store(tmp_path)
    broker = FakeBroker({("EURUSD", "M5"): full_bars()})
    code, report, _ = run_cycle_with_broker(db, broker, monkeypatch)
    assert code == EXIT_OK and report["drain"]["resolved"] == 1
    first_calls = len(broker.fetch_calls)

    # Cycle 2: ledger row is terminal — no re-fetch, no re-write.
    code2, report2, _ = run_cycle_with_broker(db, broker, monkeypatch)
    assert code2 == EXIT_OK
    assert report2["phase"] == "noop"
    assert len(broker.fetch_calls) == first_calls  # zero re-fetches
    with open_writer(db) as w:
        n = w._conn.execute(
            "SELECT count(*) FROM bars WHERE symbol='EURUSD' AND timeframe='M5'"
        ).fetchone()[0]
    assert n == len(slots(epoch(0), epoch(9)))  # no duplicates


def test_covered_window_superseded_not_refetched(tmp_path, monkeypatch):
    # Rin L3: bars already stored → row superseded WITHOUT an IPC fetch.
    db = make_store(tmp_path, ledger_gap=False)
    with open_writer(db) as w:
        w.record_gap("EURUSD", "M5", epoch(0), epoch(9), reason="gap-detected")
        for ts in slots(epoch(0), epoch(9)):
            w.upsert_backfill_bars("EURUSD", "M5", [make_bar(ts)])
    broker = FakeBroker()
    code, report, _ = run_cycle_with_broker(db, broker, monkeypatch)
    assert code == EXIT_OK
    assert report["drain"]["superseded"] == 1
    assert broker.fetch_calls == []  # never re-backfill covered ranges


def test_partial_row_stays_partial_and_refetches_next_cycle(tmp_path, monkeypatch):
    # Depth-cap shape: broker serves only part of the window.
    db = make_store(tmp_path)
    partial = [make_bar(ts) for ts in slots(epoch(0), epoch(4))]
    broker = FakeBroker({("EURUSD", "M5"): partial})
    code, report, _ = run_cycle_with_broker(db, broker, monkeypatch)
    assert code == EXIT_OK
    assert report["drain"]["partial"] == 1
    with open_writer(db) as w:
        statuses = {r["status"] for r in w.gap_rows(statuses=("pending", "partial"))}
    assert statuses == {"partial"}

    # Later cycle with deeper history available → row resolves.
    broker.bars_by_key[("EURUSD", "M5")] = full_bars()
    code2, report2, _ = run_cycle_with_broker(db, broker, monkeypatch)
    assert code2 == EXIT_OK
    assert report2["drain"]["resolved"] == 1
    with open_writer(db) as w:
        statuses2 = {r["status"] for r in w.gap_rows(statuses=("pending", "partial"))}
    assert statuses2 == set()


def test_fetch_error_isolated_one_bad_row_stops_nothing(tmp_path, monkeypatch):
    # Two rows; every fetch raises — the EURUSD row stays honestly pending
    # (fetch-error detail), the covered GBPUSD row is superseded (no fetch).
    db = make_store(tmp_path)
    with open_writer(db) as w:
        w.record_gap("GBPUSD", "M5", epoch(0), epoch(9), reason="gap-detected")
        for ts in slots(epoch(0), epoch(9)):
            w.upsert_backfill_bars("GBPUSD", "M5", [make_bar(ts)])
    broker = FakeBroker()

    def _boom(*a, **k):
        raise RuntimeError("broker hiccup (fake)")

    broker.fetch_trendbars = _boom
    code, report, _ = run_cycle_with_broker(db, broker, monkeypatch)
    assert code == EXIT_OK
    assert report["drain"]["pending"] == 1
    assert report["drain"]["superseded"] == 1
    with open_writer(db) as w:
        statuses = {r["status"] for r in w.gap_rows(statuses=("pending", "partial"))}
    assert statuses == {"pending"}  # honest, not fabricated


# ── AC2: never contends with the LiveWriter ──

def test_lock_held_transient_zero_store_access(tmp_path, monkeypatch):
    # Hold the flock from the test to stand in for a live LiveWriter holder.
    db = make_store(tmp_path)
    lock_path = db.with_suffix(".lock")
    holder = os.getpid()
    with open(lock_path, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.seek(0)
        fh.truncate()
        fh.write(str(holder))
        fh.flush()
        code, report, _ = run_cycle_with_broker(db, FakeBroker(), monkeypatch)
        fcntl.flock(fh, fcntl.LOCK_UN)
    assert code == EXIT_TRANSIENT
    assert report["reason"] == "locked"
    assert report["holder_pid"] == str(holder)
    assert report["phase"] == "skipped"
    # The rows must still be pending — the locked cycle wrote nothing.
    with open_writer(db) as w:
        pend = {r["status"] for r in w.gap_rows(statuses=("pending",))}
        n = w._conn.execute("SELECT count(*) FROM bars").fetchone()[0]
    assert pend == {"pending"}
    assert n == 0


# ── broker transient lanes ──

def test_broker_unavailable_ping_transient_nothing_written(tmp_path, monkeypatch):
    db = make_store(tmp_path)
    broker = FakeBroker(fail_ping=True)
    code, report, _ = run_cycle_with_broker(db, broker, monkeypatch)
    assert code == EXIT_TRANSIENT
    assert report["reason"] == "broker-unavailable"
    assert broker.fetch_calls == []  # probe fired BEFORE any fetch
    assert broker.pings == 1
    with open_writer(db) as w:
        statuses = {r["status"] for r in w.gap_rows(statuses=("pending",))}
        n = w._conn.execute("SELECT count(*) FROM bars").fetchone()[0]
    assert statuses == {"pending"}
    assert n == 0


def test_session_down_mid_drain_rows_stay_pending(tmp_path, monkeypatch):
    # Mid-drain session drop: the drainer's per-row isolation surfaces it
    # as fetch-error rows that stay honestly 'pending' (committed writes
    # stay; the next cycle retries) — the drain never fabricates.
    db = make_store(tmp_path)
    broker = FakeBroker(session_down=True)
    code, report, _ = run_cycle_with_broker(db, broker, monkeypatch)
    assert code == EXIT_OK
    assert report["drain"]["pending"] == 1
    # fetch WAS attempted (session died inside it) — the per-row
    # isolation caught it; nothing fabricated, nothing committed.
    # (FakeBroker raises before recording the call, so fetch_calls stays
    # empty here by construction.)
    with open_writer(db) as w:
        statuses = {r["status"] for r in w.gap_rows(statuses=("pending",))}
        n = w._conn.execute("SELECT count(*) FROM bars").fetchone()[0]
    assert statuses == {"pending"}
    assert n == 0


# ── env contract + daemon loop ──

def test_refuses_without_ayumi_collector_env(tmp_path, monkeypatch):
    db = make_store(tmp_path, ledger_gap=False)
    monkeypatch.delenv("AYUMI_COLLECTOR", raising=False)
    assert run(["--db", str(db), "--once"]) == EXIT_INTERNAL


def test_missing_db_is_internal(tmp_path, monkeypatch):
    monkeypatch.setenv("AYUMI_COLLECTOR", "1")
    assert run(["--db", str(tmp_path / "absent.duckdb"), "--once"]) == EXIT_INTERNAL


def test_daemon_loop_backoff_and_max_cycles(tmp_path, monkeypatch):
    db = make_store(tmp_path, ledger_gap=False)
    monkeypatch.setenv("AYUMI_COLLECTOR", "1")
    sleeps: list[int] = []
    monkeypatch.setattr(cb3_collector.time, "sleep", sleeps.append)

    # Cycle 1 transient (lock held via a real flock), cycle 2 free no-op.
    lock_path = db.with_suffix(".lock")
    fh = open(lock_path, "a+")
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    code1 = run(["--db", str(db), "--interval-s", "60", "--max-cycles", "1"])
    fcntl.flock(fh, fcntl.LOCK_UN)
    fh.close()
    assert code1 == EXIT_TRANSIENT
    assert sleeps == [60]  # first backoff = interval

    code2 = run(["--db", str(db), "--interval-s", "60", "--max-cycles", "1"])
    assert code2 == EXIT_OK  # free lock + empty ledger → clean no-op cycle


def test_ipc_window_fetch_filters_window():
    broker = FakeBroker({("EURUSD", "M5"): full_bars() + [make_bar(epoch(99))]})
    fetch = ipc_window_fetch(_BoundFake(broker, None), 500)
    bars = fetch("EURUSD", "M5", epoch(0), epoch(9))
    assert [b["ts"] for b in bars] == slots(epoch(0), epoch(9))
