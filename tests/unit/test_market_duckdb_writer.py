"""Unit tests: MarketDuckDbWriter — engine live-writer + gap ledger (card 8254eefb).

Covers the checklist edge cases against a real DuckDB file (tmp_path — the
tests/conftest.py card-84df1bcc guard fails any test writing under data/):
- idempotent re-ingest: same (symbol, timeframe, ts) upserts, last write wins;
- MarketHub callback adapter: 'SYMBOL:period' keys -> labelled timeframes,
  4 symbols x M15/M30/H1 shape;
- connection-loss resume: restart continues from DB max(ts) — no duplicate
  bars, missed window recorded in gap_ledger;
- feed-halt staleness: bar period-start older than the effective budget
  (max(max_stale_age_seconds, 1.5 x bar period)) is REFUSED for the live
  table + flagged in the ledger (never a silent stale backfill);
- competing-session / credential edges live in test_shared_connection_manager.py
  and the run-mode entry (fail loud before writer construction).
"""

import queue
import sys
import time as _time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb
import pytest

# Ensure src/forex_bot is importable (repo convention; pythonpath also set
# in pytest.ini — this header keeps the file runnable standalone).
_SRC = str(Path(__file__).resolve().parents[3] / "src" / "forex_bot")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from storage.market_duckdb_writer import (
    DEFAULT_TIMEFRAMES_MIN,
    DEFAULT_MAX_STALE_AGE_SECONDS,
    MarketDuckDbWriter,
    _BrokerTick,
    run_live_acquisition,
    timeframe_label,
    timeframe_seconds,
)

BASE = (
    datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(hours=1)
)  # dynamic: ~1h old, inside the 2h live staleness budget
ALL_SYMBOLS = ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")
ALL_TFS_MIN = (15, 30, 60)


class _RecordingHub:
    def __init__(self):
        self.events = []

    def ingest_tick(self, tick, symbol):
        self.events.append((tick, symbol))


def test_feed_event_queue_decouples_reader_and_freshness_does_not_park(tmp_path):
    writer = MarketDuckDbWriter(tmp_path / "market.duckdb")
    try:
        hub = _RecordingHub()
        assert writer.enqueue_feed_event("tick", {"symbol": "EURUSD", "bid": 1.1, "ask": 1.2})
        assert hub.events == []
        assert writer.drain_feed_events(hub) == 1
        assert len(hub.events) == 1
        writer._lock.acquire()
        started = _time.monotonic()
        assert writer.freshness(["EURUSD"]) == {"_lock_timeout": True}
        assert _time.monotonic() - started < 1.0
        writer._lock.release()
        writer._feed_events = queue.Queue(maxsize=1)
        writer.enqueue_feed_event("tick", {"symbol": "EURUSD", "bid": 1.1, "ask": 1.2})
        original_lock = writer._lock
        class _NoEnqueueLock:
            def __enter__(self):
                raise AssertionError("overflow enqueue must not acquire writer lock")
            def __exit__(self, *args):
                return False
        writer._lock = _NoEnqueueLock()
        assert not writer.enqueue_feed_event("bar", {
            "symbol": "EURUSD", "period_minutes": 15,
            "time": "2026-11-23T00:00:00+00:00",
            "open": 1.0, "high": 1.2, "low": 0.9, "close": 1.1,
        })
        writer._lock = original_lock
        assert writer.drain_feed_events(hub) == 2
        gaps = writer.gap_rows()
        assert gaps[-1]["reason"] == "feed-queue-overflow drop-newest"
    finally:
        writer.close()


def _bar_writer(tmp_path, **kwargs) -> MarketDuckDbWriter:
    return MarketDuckDbWriter(tmp_path / "market.duckdb", **kwargs)


def _ts(minutes_off: int) -> datetime:
    return BASE + timedelta(minutes=minutes_off)


def _rows(db_path: Path, table: str = "bars") -> list[tuple]:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        return con.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall()
    finally:
        con.close()


# ── timeframe helpers ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("minutes", "label"),
    [(15, "M15"), (30, "M30"), (60, "H1"), (5, "M5"), (240, "H4"), (1440, "D1")],
)
def test_timeframe_label_roundtrip(minutes, label):
    assert timeframe_label(minutes) == label
    assert timeframe_seconds(label) == minutes * 60


def test_h4_label_is_exclusive_to_240():
    """Card efdc0d3b: only 240 minutes maps to 'H4' — no other supported
    duration collides with the H4 label."""
    others = (1, 5, 15, 30, 60, 1440)
    assert timeframe_label(240) == "H4"
    assert all(timeframe_label(m) != "H4" for m in others)


def test_default_timeframes_pinned_with_h4():
    """Card efdc0d3b (A): the live-lane default timeframes are exactly
    (15, 30, 60, 240) — H4 rides the SAME feed IPC client + writer."""
    assert DEFAULT_TIMEFRAMES_MIN == (15, 30, 60, 240)


def test_h4_bar_upserts_exactly_once(tmp_path):
    """Card efdc0d3b (A): an H4 bar upserts idempotently — same
    (symbol, 'H4', ts) key writes one row, last write wins."""
    ts = datetime.now(timezone.utc) - timedelta(minutes=30)
    with _bar_writer(tmp_path) as w:
        assert w.upsert_live_bar("EURUSD", "H4", ts, 1.0, 1.2, 0.9, 1.1, 5)
        assert w.upsert_live_bar("EURUSD", "H4", ts, 1.0, 1.25, 0.9, 1.15, 6)
        assert w.stale_refused == 0
    rows = _rows(tmp_path / "market.duckdb")
    assert len(rows) == 1
    assert rows[0][1] == "H4"
    assert rows[0][6] == 1.15  # close: last write wins
    assert rows[0][7] == 6      # volume: last write wins


def test_timeframe_helpers_reject_unknown():
    with pytest.raises(ValueError):
        timeframe_label(7)
    with pytest.raises(ValueError):
        timeframe_seconds("X7")


# ── idempotent upsert ─────────────────────────────────────────────────────────


def test_upsert_idempotent_same_key_last_write_wins(tmp_path):
    db_path = tmp_path / "market.duckdb"
    with _bar_writer(tmp_path) as w:
        assert w.upsert_live_bar("EURUSD", "M15", _ts(0), 1.0, 1.1, 0.9, 1.05, 12)
        assert w.upsert_live_bar("EURUSD", "M15", _ts(0), 1.0, 1.2, 0.95, 1.07, 14)
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        rows = con.execute(
            "SELECT symbol, timeframe, timestamp_utc, high, low, close, volume FROM bars"
        ).fetchall()
    finally:
        con.close()
    assert len(rows) == 1, "same (symbol, timeframe, ts) must not duplicate"
    symbol, timeframe, ts_utc, high, low, close, volume = rows[0]
    assert (symbol, timeframe) == ("EURUSD", "M15")
    assert ts_utc == int(_ts(0).timestamp())
    assert (high, low, close, volume) == (1.2, 0.95, 1.07, 14)


def test_timestamp_utc_is_epoch_seconds_utc(tmp_path):
    """check_bar_freshness.py reads MAX(timestamp_utc) as epoch seconds."""
    with _bar_writer(tmp_path) as w:
        w.upsert_live_bar("XAUUSD", "H1", _ts(0), 2000.0, 2001.0, 1999.0, 2000.5, 3)
    stored = _rows(tmp_path / "market.duckdb")[0][2]
    assert stored == int(_ts(0).timestamp())
    age = _time.time() - stored
    assert 0 <= age <= DEFAULT_MAX_STALE_AGE_SECONDS  # recent vs wall clock


def test_naive_timestamp_assumed_utc(tmp_path):
    naive = BASE.replace(tzinfo=None)
    with _bar_writer(tmp_path) as w:
        assert w.upsert_live_bar("GBPUSD", "M30", naive, 1.0, 1.1, 0.9, 1.0, 5)
    stored = _rows(tmp_path / "market.duckdb")[0][2]
    assert stored == int(BASE.timestamp())


# ── hub callback adapter + full matrix shape ─────────────────────────────────


def test_on_bar_closed_adapter_writes_labelled_bar(tmp_path):
    bar = {"time": _ts(0), "open": 1.0, "high": 1.2, "low": 0.9, "close": 1.1, "volume": 7}
    with _bar_writer(tmp_path) as w:
        assert w.on_bar_closed("EURUSD:15", bar)
    symbol, timeframe, ts_utc = _rows(tmp_path / "market.duckdb")[0][:3]
    assert (symbol, timeframe) == ("EURUSD", "M15")
    assert ts_utc == int(_ts(0).timestamp())


def test_full_matrix_four_symbols_three_timeframes(tmp_path):
    with _bar_writer(tmp_path) as w:
        for symbol in ALL_SYMBOLS:
            for tf in ALL_TFS_MIN:
                bar = {
                    "time": _ts(0), "open": 1.0, "high": 1.1,
                    "low": 0.9, "close": 1.05, "volume": 1,
                }
                assert w.on_bar_closed(f"{symbol}:{tf}", bar)
    con = duckdb.connect(str(tmp_path / "market.duckdb"), read_only=True)
    try:
        pairs = con.execute("SELECT symbol, timeframe FROM bars ORDER BY symbol, timeframe").fetchall()
    finally:
        con.close()
    expected = sorted(
        (symbol, timeframe_label(tf)) for symbol in ALL_SYMBOLS for tf in ALL_TFS_MIN
    )
    assert pairs == expected, "4 symbols x M15/M30/H1 must land as labelled rows"
    assert w.bars_written == 12


# ── connection-loss resume: no duplicates, gap recorded ──────────────────────


def test_resume_from_db_no_duplicate_and_gap_recorded(tmp_path):
    db_path = tmp_path / "market.duckdb"
    # Session 1: bars at t0, t+15m; then the connection drops.
    with _bar_writer(tmp_path) as w:
        w.upsert_live_bar("EURUSD", "M15", _ts(0), 1.0, 1.1, 0.9, 1.0, 1)
        w.upsert_live_bar("EURUSD", "M15", _ts(15), 1.0, 1.1, 0.9, 1.0, 1)
    # Session 2 (restart): stream resumes 3 periods later — the two missed
    # M15 windows must be ledgered, and no bar duplicated.
    with _bar_writer(tmp_path) as w2:
        assert w2.upsert_live_bar("EURUSD", "M15", _ts(60), 1.0, 1.1, 0.9, 1.0, 1)
        assert w2.gaps_recorded == 1
        pending = w2.pending_gaps()
    assert len(pending) == 1
    gap = pending[0]
    assert (gap["symbol"], gap["timeframe"]) == ("EURUSD", "M15")
    assert gap["reason"] == "gap-detected"
    assert gap["gap_start_ts"] == int(_ts(30).timestamp())
    assert gap["gap_end_ts"] == int(_ts(45).timestamp())
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        bars = con.execute(
            "SELECT timestamp_utc FROM bars ORDER BY timestamp_utc"
        ).fetchall()
        ledger = con.execute("SELECT COUNT(*) FROM gap_ledger").fetchone()[0]
    finally:
        con.close()
    assert [b[0] for b in bars] == [int(_ts(m).timestamp()) for m in (0, 15, 60)]
    assert ledger == 1


def test_contiguous_bars_record_no_gap(tmp_path):
    with _bar_writer(tmp_path) as w:
        w.upsert_live_bar("USDJPY", "H1", _ts(0), 150.0, 150.2, 149.8, 150.1, 2)
        w.upsert_live_bar("USDJPY", "H1", _ts(60), 150.1, 150.3, 150.0, 150.2, 2)
    assert w.gaps_recorded == 0
    assert w.pending_gaps() == []


def test_late_arrival_backwards_ts_is_plain_upsert_not_gap(tmp_path):
    with _bar_writer(tmp_path) as w:
        w.upsert_live_bar("EURUSD", "M15", _ts(30), 1.0, 1.1, 0.9, 1.0, 1)
        # An older-period bar arriving late (idempotent rewrite, no gap).
        assert w.upsert_live_bar("EURUSD", "M15", _ts(15), 1.0, 1.1, 0.9, 1.0, 1)
    assert w.gaps_recorded == 0


# ── feed-halt staleness: never silently backfill live rows ───────────────────


def test_stale_replay_refused_and_ledgered(tmp_path):
    stale_ts = datetime.now(timezone.utc) - timedelta(
        seconds=DEFAULT_MAX_STALE_AGE_SECONDS + 3600
    )
    with _bar_writer(tmp_path) as w:
        assert w.upsert_live_bar("EURUSD", "M15", stale_ts, 1.0, 1.1, 0.9, 1.0, 1) is False
        assert w.stale_refused == 1
        pending = w.pending_gaps()
    assert _rows(tmp_path / "market.duckdb") == [], "live table must stay untouched"
    assert len(pending) == 1
    assert pending[0]["reason"] == "stale-replay-refused"
    assert pending[0]["gap_start_ts"] == int(stale_ts.timestamp())


def test_fresh_bar_within_budget_writes(tmp_path):
    recent = datetime.now(timezone.utc) - timedelta(minutes=5)
    with _bar_writer(tmp_path) as w:
        assert w.upsert_live_bar("EURUSD", "M15", recent, 1.0, 1.1, 0.9, 1.0, 1)
    assert len(_rows(tmp_path / "market.duckdb")) == 1


def test_scaled_budget_accepts_h4_period_start_inside_1_5_periods(tmp_path):
    """LOW-2 (Rin r1): effective budget scales per timeframe. An H4 bar is
    ~4h old at close (ts = PERIOD START); the flat 2h budget would refuse
    EVERY H4 bar. 3h-old period start < 1.5 x 4h = 6h -> writes."""
    ts = datetime.now(timezone.utc) - timedelta(hours=3)
    with _bar_writer(tmp_path) as w:
        assert w.upsert_live_bar("EURUSD", "H4", ts, 1.0, 1.1, 0.9, 1.0, 1)
    assert len(_rows(tmp_path / "market.duckdb")) == 1
    assert w.stale_refused == 0


def test_scaled_budget_accepts_d1_period_start_inside_1_5_periods(tmp_path):
    """Same rule at the extreme: D1 budget floors at 1.5 x 24h = 36h, so a
    bar whose period started 20h ago is current at write time."""
    ts = datetime.now(timezone.utc) - timedelta(hours=20)
    with _bar_writer(tmp_path) as w:
        assert w.upsert_live_bar("XAUUSD", "D1", ts, 2000.0, 2001.0, 1999.0, 2000.5, 3)
    assert len(_rows(tmp_path / "market.duckdb")) == 1
    assert w.stale_refused == 0


def test_small_timeframe_flat_budget_still_refused(tmp_path):
    """The scaling is a FLOOR: M15 keeps the flat 2h budget — a 3h-old M15
    period start is still stale-refused and ledgered."""
    ts = datetime.now(timezone.utc) - timedelta(hours=3)
    with _bar_writer(tmp_path) as w:
        assert w.upsert_live_bar("EURUSD", "M15", ts, 1.0, 1.1, 0.9, 1.0, 1) is False
        assert w.stale_refused == 1
        pending = w.pending_gaps()
    assert len(pending) == 1 and pending[0]["reason"] == "stale-replay-refused"


def test_h4_beyond_scaled_budget_still_refused(tmp_path):
    """Beyond 1.5 periods the H4 bar is stale again: 7h > 6h scaled budget."""
    ts = datetime.now(timezone.utc) - timedelta(hours=7)
    with _bar_writer(tmp_path) as w:
        assert w.upsert_live_bar("EURUSD", "H4", ts, 1.0, 1.1, 0.9, 1.0, 1) is False
        assert w.stale_refused == 1
        pending = w.pending_gaps()
    assert _rows(tmp_path / "market.duckdb") == []
    assert pending[0]["reason"] == "stale-replay-refused"


def test_allow_stale_flag_writes_explicitly(tmp_path):
    """Operator escape hatch: explicit allow_stale writes regardless of age."""
    stale_ts = datetime.now(timezone.utc) - timedelta(hours=6)
    with _bar_writer(tmp_path, allow_stale=True) as w:
        assert w.upsert_live_bar("EURUSD", "M15", stale_ts, 1.0, 1.1, 0.9, 1.0, 1)
    assert len(_rows(tmp_path / "market.duckdb")) == 1
    assert w.stale_refused == 0


def test_stale_refusal_does_not_poison_continuity(tmp_path):
    """After a refused stale bar, the next CURRENT bar writes cleanly."""
    stale_ts = datetime.now(timezone.utc) - timedelta(hours=5)
    recent = datetime.now(timezone.utc) - timedelta(minutes=1)
    with _bar_writer(tmp_path) as w:
        assert w.upsert_live_bar("GBPUSD", "M30", stale_ts, 1.0, 1.1, 0.9, 1.0, 1) is False
        assert w.upsert_live_bar("GBPUSD", "M30", recent, 1.0, 1.1, 0.9, 1.0, 1)
        reasons = {g["reason"] for g in w.pending_gaps()}
    bars = _rows(tmp_path / "market.duckdb")
    assert len(bars) == 1 and bars[0][2] == int(recent.timestamp())
    assert reasons == {"stale-replay-refused"}


# ── single-writer + status surface ───────────────────────────────────────────


def test_second_writer_process_lock_refused(tmp_path):
    """Single-writer contract: a second exclusive writer on the same file fails loud."""
    with _bar_writer(tmp_path):
        with pytest.raises(RuntimeError, match="single-writer contract"):
            _bar_writer(tmp_path)


def test_freshness_and_stats_surface(tmp_path):
    recent = datetime.now(timezone.utc) - timedelta(minutes=10)
    with _bar_writer(tmp_path) as w:
        w.upsert_live_bar("EURUSD", "M15", recent, 1.0, 1.1, 0.9, 1.0, 1)
        w.upsert_live_bar("EURUSD", "H1", recent, 1.0, 1.1, 0.9, 1.0, 1)
        ages = w.freshness(("EURUSD",))
    assert set(ages) == {"EURUSD:M15", "EURUSD:H1"}
    assert all(a is not None and 0 <= a < 3600 for a in ages.values())
    stats = w.stats()
    assert stats["bars_written"] == 2
    assert stats["stale_refused"] == 0


def test_write_after_close_is_contained(tmp_path):
    w = _bar_writer(tmp_path)
    w.close()
    assert w.upsert_live_bar("EURUSD", "M15", _ts(0), 1.0, 1.1, 0.9, 1.0, 1) is False
    assert w.write_errors == 0
    assert w.pending_gaps() == []


# ── run-mode exit-code contract (LOW-1, Rin r1) ──────────────────────────────


def test_run_mode_broker_unavailable_returns_3(monkeypatch, capsys, tmp_path):
    """CB2 (card d7776922): broker down at start = transient exit 3 — the
    supervisor restarts until the broker session is up. NO direct-connect
    fallback exists (RULE #1); credential custody belongs to the broker,
    so the old consumer-side CTRADER_OPENAPI_ACCOUNT_ID validation is gone."""
    import types

    class _UnavailableClient:
        def __init__(self, **kw):
            pass

        def subscribe(self, channels, symbols):
            raise __import__(
                "ctrader_broker", fromlist=["BrokerUnavailableError"]
            ).BrokerUnavailableError("broker socket absent")

    import ctrader_broker as broker_pkg
    monkeypatch.setattr(broker_pkg, "BrokerFeedClient", _UnavailableClient)
    monkeypatch.setenv("CTRADER_OPENAPI_ACCOUNT_ID", "")  # no longer required
    rc = run_live_acquisition(["--db", str(tmp_path / "unused.duckdb")])
    assert rc == 3


def test_run_mode_broker_client_receives_bars_and_stops_clean(
    monkeypatch, capsys, tmp_path
):
    """CB2 happy-path seam: the writer subscribes bar+tick via the broker
    feed CLIENT, writes broker bars, and stops clean on SIGTERM."""
    import os
    import signal as _signal
    import threading
    import ctrader_broker as broker_pkg
    from datetime import datetime, timezone

    written: list[tuple[str, dict]] = []

    class _FakeBrokerFeedClient:
        instances: list = []

        def __init__(self, **kw):
            self._on_event = kw["on_event"]
            self.closed = False
            type(self).instances.append(self)

        def subscribe(self, channels, symbols):
            assert channels == ["bar", "tick"]
            assert "EURUSD" in [s.upper() for s in symbols]
            # Deliver one closed bar through the broker event path.
            self._on_event("bar", {
                "symbol": "EURUSD", "timeframe": "M1", "period_minutes": 1,
                "time": datetime.now(timezone.utc).isoformat(),
                "open": 1.1, "high": 1.2, "low": 1.0, "close": 1.15, "volume": 10,
            })
            # Arm a deferred SIGTERM so the acquisition loop exits cleanly.
            t = threading.Timer(
                0.4, lambda: os.kill(os.getpid(), _signal.SIGTERM)
            )
            t.daemon = True
            t.start()

        def close(self):
            self.closed = True

    monkeypatch.setattr(broker_pkg, "BrokerFeedClient", _FakeBrokerFeedClient)
    db = tmp_path / "bars.duckdb"
    rc = run_live_acquisition(
        ["--db", str(db), "--symbols", "EURUSD", "--timeframes", "1",
         "--heartbeat-seconds", "0.05"]
    )
    assert rc == 0
    client = _FakeBrokerFeedClient.instances[-1]
    assert client.closed, "feed client must be closed on shutdown"
    writer = type(
        "probe", (), {}
    )
    from storage.market_duckdb_writer import MarketDuckDbWriter
    w = MarketDuckDbWriter(str(db))
    try:
        assert w.known_symbols() == ["EURUSD"]
        min_ts, max_ts = w.bar_range("EURUSD", "M1")
        assert min_ts is not None, "broker bar was persisted"
    finally:
        w.close()


# ── card efdc0d3b: H4 rides the same single broker feed client ───────────────


def test_run_mode_default_h4_single_feed_client_no_second_session(
    monkeypatch, tmp_path
):
    """Card efdc0d3b (A) RULE #1: with the default timeframes (now incl.
    240), the writer requests H4 through the SAME injected feed IPC client
    and constructs NO additional broker session/client — the construction
    count is unchanged versus a run WITHOUT 240 in the list. The delivered
    H4 broker bar persists under timeframe 'H4'."""
    import os
    import signal as _signal
    import threading
    from datetime import datetime, timezone
    import ame_market_hub as hub_pkg
    import ctrader_broker as broker_pkg

    constructed: list = []
    attach_calls: list = []

    class _CountingFeedClient:
        def __init__(self, **kw):
            self._on_event = kw["on_event"]
            constructed.append(self)

        def subscribe(self, channels, symbols):
            assert channels == ["bar", "tick"]
            # Deliver one closed H4 bar through the broker event path.
            self._on_event("bar", {
                "symbol": "EURUSD", "timeframe": "H4", "period_minutes": 240,
                "time": datetime.now(timezone.utc).isoformat(),
                "open": 1.1, "high": 1.2, "low": 1.0, "close": 1.15, "volume": 10,
            })
            # Arm a deferred SIGTERM so the acquisition loop exits cleanly.
            t = threading.Timer(
                0.4, lambda: os.kill(os.getpid(), _signal.SIGTERM)
            )
            t.daemon = True
            t.start()

        def close(self):
            pass

    class _RecordingHub:
        def attach_symbol(self, symbol, timeframes):
            attach_calls.append((symbol, tuple(timeframes)))

        def register_bar_callback(self, cb):
            pass

        def stats(self):
            return {"total_bars": 0}

        def ingest_tick(self, tick, symbol):
            pass

    monkeypatch.setattr(broker_pkg, "BrokerFeedClient", _CountingFeedClient)
    monkeypatch.setattr(hub_pkg, "MarketHub", _RecordingHub)

    # Run 1 — DEFAULT timeframes (includes 240/H4).
    db = tmp_path / "h4_default.duckdb"
    rc = run_live_acquisition(
        ["--db", str(db), "--symbols", "EURUSD", "--heartbeat-seconds", "0.05"]
    )
    assert rc == 0
    assert len(constructed) == 1, "exactly ONE broker feed client per run"
    assert ("EURUSD", (15, 30, 60, 240)) in attach_calls, (
        "default lane must request H4 through the hub attach"
    )
    rows = _rows(db)
    assert [r[1] for r in rows] == ["H4"]

    # Run 2 — explicit list WITHOUT 240: construction count is unchanged.
    constructed.clear()
    attach_calls.clear()
    rc2 = run_live_acquisition(
        ["--db", str(tmp_path / "no_h4.duckdb"), "--symbols", "EURUSD",
         "--timeframes", "1", "--heartbeat-seconds", "0.05"]
    )
    assert rc2 == 0
    assert len(constructed) == 1, (
        "adding 240 to the default list must NOT construct an extra "
        "broker session/client (RULE #1)"
    )


# ── CB2 r2 (rin M1/M2): refusal exit-code split + attach-stall guard ────────


def test_run_mode_bad_request_refusal_returns_2(monkeypatch, tmp_path):
    """CB2 r2 (rin M1): an E_BAD_REQUEST subscription refusal is
    config-shaped — restarting can never fix it — so the writer must exit
    HUMAN-REQUIRED 2, not transient 3 (no restart loop on a bad request)."""
    import ctrader_broker as broker_pkg
    from ctrader_broker.errors import BrokerProtocolError

    class _BadReqClient:
        def __init__(self, **kw):
            pass

        def subscribe(self, channels, symbols):
            raise BrokerProtocolError(
                "symbols not subscribed on the live feed: ['BADSYM']",
                error_code="E_BAD_REQUEST",
            )

        def close(self):
            pass

    monkeypatch.setattr(broker_pkg, "BrokerFeedClient", _BadReqClient)
    rc = run_live_acquisition(
        ["--db", str(tmp_path / "unused.duckdb"), "--symbols", "BADSYM"]
    )
    assert rc == 2


def test_run_mode_not_connected_refusal_returns_3(monkeypatch, tmp_path):
    """E_NOT_CONNECTED refusal stays TRANSIENT (exit 3 — supervisor
    restarts until the broker session is operational)."""
    import ctrader_broker as broker_pkg
    from ctrader_broker.errors import BrokerProtocolError

    class _NotConnectedClient:
        def __init__(self, **kw):
            pass

        def subscribe(self, channels, symbols):
            raise BrokerProtocolError(
                "session not operational — refusing feed subscription",
                error_code="E_NOT_CONNECTED",
            )

        def close(self):
            pass

    monkeypatch.setattr(broker_pkg, "BrokerFeedClient", _NotConnectedClient)
    rc = run_live_acquisition(["--db", str(tmp_path / "unused.duckdb")])
    assert rc == 3


def test_attach_stall_expired_semantics():
    """CB2 r2 (rin M2/L5): the attach-stall guard fires only while NO feed
    event has EVER arrived since an acknowledged subscribe; the first
    event disarms it permanently (market-closed weekends must not
    false-positive after attach is proven)."""
    from storage.market_duckdb_writer import _attach_stall_expired

    t0 = 1000.0
    # No event ever, budget elapsed → config fault, exit-2 class.
    assert _attach_stall_expired(t0, t0, 1800.0, now=t0 + 1801) is True
    # No event ever, inside budget → still waiting.
    assert _attach_stall_expired(t0, t0, 1800.0, now=t0 + 1799) is False
    # Any event arrived → permanently disarmed, however long since.
    assert _attach_stall_expired(t0, t0 + 1, 1800.0, now=t0 + 10**6) is False


def test_run_mode_attach_stall_returns_2(monkeypatch, tmp_path):
    """CB2 r2 (rin M2 backstop): an acknowledged subscription that never
    produces a feed event within the budget exits human-required 2 —
    likely unsupported symbols must page a human, never silently yield
    zero bars (card 003367a8)."""
    import os
    import signal as _signal
    import threading
    import ctrader_broker as broker_pkg

    class _SilentClient:
        def __init__(self, **kw):
            pass

        def subscribe(self, channels, symbols):
            # Acknowledge, then SIGTERM soon after the guard fires so the
            # loop terminates deterministically either way.
            def _stop():
                os.kill(os.getpid(), _signal.SIGTERM)
            threading.Timer(3.0, _stop).start()

        def close(self):
            pass

    monkeypatch.setattr(broker_pkg, "BrokerFeedClient", _SilentClient)
    rc = run_live_acquisition(
        ["--db", str(tmp_path / "stall.duckdb"), "--symbols", "EURUSD",
         "--timeframes", "1", "--heartbeat-seconds", "0.05",
         "--feed-stall-seconds", "0.2"]
    )
    assert rc == 2


# ── broker tick contract: mid derivation (card afbe0697 D1) ───────────────


def test_broker_tick_derives_mid_from_bid_ask_when_mid_absent():
    """SEV-1 (card afbe0697): card-49ede470 broker IPC ticks are mid-less
    ({"symbol","ts","bid","ask"}). _BrokerTick must derive
    mid=(bid+ask)/2 — None mid seeded poisoned bars (open=close=None) whose
    first roll raised max(None, None) TypeError on every later tick."""
    payload = {
        "symbol": "EURUSD",
        "ts": 1762160400,
        "bid": 1.10000,
        "ask": 1.10010,
    }
    tick = _BrokerTick(payload)
    assert tick.bid == 1.10000
    assert tick.ask == 1.10010
    assert tick.mid == pytest.approx(1.10005), (
        "mid-less broker tick must derive mid from the quote"
    )
    from datetime import datetime as _dt, timezone as _tz
    assert tick.timestamp == _dt(2025, 11, 3, 9, 0, tzinfo=_tz.utc)


def test_broker_tick_explicit_mid_wins_over_derivation():
    payload = {"symbol": "EURUSD", "ts": 1762160400, "bid": 1.1, "ask": 1.1002,
               "mid": 1.1001}
    assert _BrokerTick(payload).mid == 1.1001


def test_broker_tick_price_fallback_kept_when_no_mid():
    payload = {"symbol": "EURUSD", "ts": 1762160400, "price": 1.10007,
               "bid": 1.1, "ask": 1.1002}
    assert _BrokerTick(payload).mid == 1.10007


def test_broker_tick_bid_ask_also_missing_rejects_loud_via_hub_path():
    """No mid, no price, no bid/ask → mid stays None and the hub's
    malformed-tick counter is the loud reject path (contract preserved)."""
    from ame_market_hub import MarketHub

    tick = _BrokerTick({"symbol": "EURUSD", "ts": 1762160400})
    assert tick.bid is None
    assert tick.ask is None
    assert tick.mid is None
    assert MarketHub._tick_is_usable(tick) is False, (
        "price-less tick must hit the hub's loud malformed path, not bar build"
    )


def test_broker_tick_nonnumeric_bid_ask_does_not_crash_and_stays_loud():
    """Derivation must be safe on garbage quotes: no crash in __init__,
    mid=None → the tick flows to the builder pre-check, which raises a
    loud ValueError contained by the hub — never a silent bogus mid."""
    import ame_market_hub as amh

    tick = _BrokerTick({"symbol": "EURUSD", "ts": 1762160400,
                        "bid": "garbage", "ask": 1.1002})
    assert tick.mid is None
    hub = amh.MarketHub()
    hub.attach_symbol("EURUSD", (15,))
    assert hub.ingest_tick(tick, "EURUSD") == []
    stats = hub.stats()
    assert stats["symbols"]["EURUSD"]["errors"] == 1, (
        "garbage-quote tick must be rejected loud via a contained error"
    )
    assert stats["bar_counts"]["EURUSD:15"] == 0

# ── bf48b0ca: legacy-DB auto-migration (WAL-aware) + freshness snapshot reader ──

def test_legacy_db_detected_and_migrated_with_pk(tmp_path):
    """Writer startup against a legacy no-PK DB archives it (bars_legacy_v1
    + pre-migration backup), rebuilds with the PK, and preserves rows."""
    db = tmp_path / "market.duckdb"
    _make_legacy_db(db)
    w = MarketDuckDbWriter(db)
    try:
        cols = _bars_pk_columns(w._conn)
        assert any(bool(row[5]) for row in cols)  # pk flag present
        rows = w._conn.execute(
            "SELECT symbol, timeframe, timestamp_utc FROM bars ORDER BY timestamp_utc"
        ).fetchall()
        assert rows == [("EURUSD", "M15", 1760000000), ("EURUSD", "M15", 1760000900)]
        assert w._last_ts[("EURUSD", "M15")] == 1760000900
    finally:
        w.close()
    archives = list(tmp_path.glob("*bars_legacy_v1_*.duckdb"))
    backups = list(tmp_path.glob("*pre_migration_*.bak.duckdb"))
    assert len(archives) == 1 and len(backups) == 1
    # Archive preserves the legacy shape (no PK flag).
    con = duckdb.connect(str(archives[0]), read_only=True)
    try:
        assert not any(bool(row[5]) for row in _bars_pk_columns(con))
    finally:
        con.close()


def test_legacy_migration_copies_pending_wal_to_recovery_artifacts(tmp_path):
    """A legacy DB copied while its WAL is pending retains WAL rows in both
    recovery artifacts after migration."""
    source = tmp_path / "source.duckdb"
    db = tmp_path / "market.duckdb"
    con = duckdb.connect(str(source))
    con.execute("PRAGMA wal_autocheckpoint='1GB'")
    con.execute(_LEGACY_DDL)
    con.execute(
        "INSERT INTO bars (symbol, timeframe, timestamp_utc, open, high, low, close, volume) "
        "VALUES ('EURUSD', 'M15', 1760000000, 1, 1, 1, 1, 1)"
    )
    # Copy the quiescent main file plus its still-live WAL to the fixture DB.
    import shutil
    shutil.copy2(source, db)
    shutil.copy2(Path(f"{source}.wal"), Path(f"{db}.wal"))
    con.close()

    w = MarketDuckDbWriter(db)
    w.close()
    archives = list(tmp_path.glob("*bars_legacy_v1_*.duckdb"))
    backups = list(tmp_path.glob("*pre_migration_*.bak.duckdb"))
    assert len(archives) == len(backups) == 1
    assert Path(f"{archives[0]}.wal").exists()
    assert Path(f"{backups[0]}.wal").exists()
    assert _rows(archives[0])[0][0] == "EURUSD"
    assert _rows(backups[0])[0][0] == "EURUSD"
    assert _rows(db)[0][0] == "EURUSD"


def test_legacy_migration_rerun_is_noop(tmp_path):
    """Second writer open on the migrated DB: no new archive copies, data
    intact (idempotency)."""
    db = tmp_path / "market.duckdb"
    _make_legacy_db(db)
    w = MarketDuckDbWriter(db)
    w.close()
    assert len(list(tmp_path.glob("*bars_legacy_v1_*.duckdb"))) == 1
    w2 = MarketDuckDbWriter(db)
    try:
        # Still exactly one archive + one backup (rerun added nothing).
        assert len(list(tmp_path.glob("*bars_legacy_v1_*.duckdb"))) == 1
        assert len(list(tmp_path.glob("*pre_migration_*.bak.duckdb"))) == 1
        assert w2._conn.execute("SELECT COUNT(*) FROM bars").fetchone()[0] == 2
    finally:
        w2.close()


def test_fresh_schema_startup_is_noop(tmp_path):
    """Modern-PK DB (or missing file): migration never fires."""
    db = tmp_path / "market.duckdb"
    MarketDuckDbWriter(db).close()
    assert list(tmp_path.glob("*legacy_v1*")) == []
    assert list(tmp_path.glob("*pre_migration*")) == []


# ── snapshot reader path (card bf48b0ca LOW-1) ───────────────────────────────


def test_freshness_snapshot_fallback_when_writer_holds_lock(tmp_path, capsys):
    """check_bar_freshness falls back to a pinned snapshot + WAL replay when
    the live DB is locked by the writer; the live file is never opened
    read-write by the reader."""
    import check_bar_freshness  # scripts/ is on pytest pythonpath

    db = tmp_path / "market.duckdb"
    snap_dir = tmp_path / "snaps"
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    w = MarketDuckDbWriter(db)  # holds the DuckDB write-lock for the whole check
    try:
        w.upsert_live_bar(
            "EURUSD", "H1", now - timedelta(minutes=30), 1.0, 1.1, 0.9, 1.05, 10
        )
        # Deterministic fix for the historical flake (card 46d7cfed, NOT the
        # speculative torn-WAL checkpoint theory — bisect evidence showed the
        # failure is DuckDB's plain connect-time allocation dying under the
        # repo-root conftest's RLIMIT_AS soft cap (8 GB, configure_pytest_defaults),
        # never during WAL replay): raise the soft AS cap back to the hard
        # limit (unbounded in normal runs) around the checker's DuckDB work.
        # With a parent-imposed hard cap this is a no-op-equivalent restore
        # (soft=hard is the max permitted). Restored in finally.
        import resource

        _soft, _hard = resource.getrlimit(resource.RLIMIT_AS)
        resource.setrlimit(resource.RLIMIT_AS, (_hard, _hard))
        try:
            rc = check_bar_freshness.main(
                [
                    "--db", str(db),
                    "--symbols", "EURUSD",
                    "--timeframe", "H1",
                    "--max-age-days", "1",
                    "--snapshot-dir", str(snap_dir),
                ]
            )
        finally:
            resource.setrlimit(resource.RLIMIT_AS, (_soft, _hard))
    finally:
        w.close()
    assert rc == 0
    out = capsys.readouterr().out
    assert "source=snapshot" in out
    assert "verdict" in out and "FRESH" in out
    # Snapshot dir holds the pinned copy; live DB untouched read-write.
    assert (snap_dir / "market.duckdb").exists()


def test_freshness_direct_read_when_unlocked(tmp_path, capsys):
    """No lock contention: direct read-only open, source=direct."""
    import check_bar_freshness

    db = tmp_path / "market.duckdb"
    w = MarketDuckDbWriter(db)
    w.upsert_live_bar(
        "EURUSD", "H1", BASE, 1.0, 1.1, 0.9, 1.05, 10
    )
    w.close()
    rc = check_bar_freshness.main(
        ["--db", str(db), "--symbols", "EURUSD", "--timeframe", "H1",
         "--max-age-days", "7"]
    )
    assert rc == 0
    assert "source=direct" in capsys.readouterr().out

def _make_legacy_db(db_path: Path) -> None:
    """Fixture: a legacy no-PK bars DB with two rows (tmp_path only —
    NEVER the live data/ayumi_market.duckdb)."""
    con = duckdb.connect(str(db_path))
    try:
        con.execute(_LEGACY_DDL)
        con.execute(
            "INSERT INTO bars (symbol, timeframe, timestamp_utc, open, high, "
            "low, close, volume) VALUES ('EURUSD', 'M15', 1760000000, 1.0, "
            "1.1, 0.9, 1.05, 100), ('EURUSD', 'M15', 1760000900, 1.05, "
            "1.2, 1.0, 1.15, 120)"
        )
    finally:
        con.close()

def _bars_pk_columns(con):
    return con.execute("PRAGMA table_info('bars')").fetchall()

_LEGACY_DDL = """
CREATE TABLE bars (
    symbol VARCHAR NOT NULL,
    timeframe VARCHAR NOT NULL,
    timestamp_utc BIGINT NOT NULL,
    open DOUBLE,
    high DOUBLE,
    low DOUBLE,
    close DOUBLE,
    volume DOUBLE,
    source VARCHAR NOT NULL DEFAULT 'live',
    quality_flags VARCHAR,
    updated_at TIMESTAMPTZ DEFAULT now()
)
"""
