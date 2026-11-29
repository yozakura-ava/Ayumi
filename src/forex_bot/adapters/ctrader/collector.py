"""cTrader collector - sole writer to the central ayumi_market DB.

Attaches to the EXISTING shared cTrader connection's MarketDataFeed as a
listener pipeline. It NEVER opens its own OpenApi connection (Owner design
constraint 2026-11-11: single connection; trader and collector share the
same session/process).

Pipeline:
  ticks (shared feed listener)
    -> TickBatchWriter  -> ticks_raw (batched inserts)
    -> M1 aggregator    -> bars upsert (source='live')
    -> M5/M15/H1 rollup -> bars upsert on bucket close
  heartbeats      -> collection_health every 30 s
  gap detection   -> per symbol/timeframe on bar close
  gap backfill    -> sequential queue over the SHARED connection's
                     historical endpoint (injected callable; never a new
                     session), recorded in backfill_log.
  ops alerts      -> data/ops/ctrader_collector_alerts.jsonl on feed stall
                     > 5 min or write failures.

DB credentials are read at runtime (AYUMI_DATABASE_URL or the credential
file) and are never logged or committed.

Borrowing the engine-owned connection (card 8254eefb, AC2)
----------------------------------------------------------
Since the engine live-writer (card 8254eefb) owns the single cTrader
session, the collector MUST NOT authenticate on its own — cTrader allows
one session per (app_id, account_id) and a second login silently evicts
the engine's. The borrow path on the shared ConnectionManager makes the
refusal explicit::

    from adapters.ctrader.connection_manager import SharedConnectionError

    # during the collector's wiring (inside the engine process):
    try:
        feed = connection_manager.borrow_market_client(borrower="collector")
    except SharedConnectionError:
        # engine owns no session yet (or another component already
        # registered a competing client — a wiring bug): wait/back off.
        # NEVER fall back to opening an independent login here.
        ...
    self.attach(feed)   # attach() below — listeners only, no new session

The borrowed object is the engine's live feed client (whatever the engine
registered via ``ConnectionManager.register_market_client`` — e.g. the
``OpenApiSpotFeed`` in the live-writer run mode); ``attach`` consumes its
listener surface and never authenticates. Repeat borrows by the same
borrower id are idempotent; release with
``connection_manager.release_market_borrow("collector")`` on shutdown.

Gap pickup from the engine's ledger: the live-writer records missed
windows (connection loss, refused stale replay) into the ``gap_ledger``
table of data/ayumi_market.duckdb with status ``'pending'``. Backfill
execution for those windows is card f96d9981's job; the pickup query is::

    SELECT symbol, timeframe, gap_start_ts, gap_end_ts, reason
    FROM gap_ledger WHERE status = 'pending' ORDER BY detected_at;

(gap_start_ts/gap_end_ts are epoch seconds UTC, window inclusive of the
first missing bar period through the last one before the stream resumed.)

Backfill-only drain + daily double-check (card f96d9981)
--------------------------------------------------------
The engine owns LIVE acquisition (Owner ruling 2026-11-15T13:21Z); this
module's f96d9981 surface is BACKFILL-ONLY. Every bar write goes through
the engine's MarketDuckDbWriter (single-writer path) and every history
read through the BORROWED engine client (borrow_market_client) — never a
second cTrader session.

    from adapters.ctrader.collector import run_gap_drain

    report = run_gap_drain(engine_writer, connection_manager)
    # borrows the engine client, drains pending ledger rows, releases

Pickup semantics (Rin L3, 8254eefb r1): each pending ledger row is FIRST
checked for coverage by bars already in the store — covered rows are
marked 'superseded' and never re-backfilled; rows the collector fills are
marked 'resolved'; rows where the fetch returned data but expected
coverage is still missing stay non-terminal 'partial' (e.g. cTrader
history depth cap — reported, never silently passed). Terminal rows are
never re-opened, so re-running a drain is a no-op.

Coverage tolerance (D6, Tomoe advisory): BTCUSD/ETHUSD use CALENDAR-DAY
boundaries — every UTC calendar date in the window needs at least one
bar; FX session/weekend seams never gate crypto. FX symbols use
open-market bar slots (market_hours.is_forex_market_closed: Friday
>=22:00Z, Saturday, Sunday <21:00Z are closed); broker holidays are not
modeled and surface as non-terminal 'partial' rather than a silent pass.

Entrypoints: run_gap_drain (ledger drain), run_daily_double_check
(sweep lookback for holes, ledger them, drain), backfill_symbol_history
(new-symbol history with honest depth-cap reporting).
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

CREDENTIAL_FILE = "/etc/postgresql/custom/ayumi_credentials.txt"
DB_HOST = "100.90.23.97"
DB_PORT = 5433
DB_NAME = "ayumi_market"

DEFAULT_TIMEFRAMES = {"M1": 1, "M5": 5, "M15": 15, "H1": 60}
FEED_LABEL = "ctrader"
STALL_ALERT_SECONDS = 300  # 5 min
HEARTBEAT_INTERVAL_SECONDS = 30
TICK_BATCH_MAX = 500
TICK_FLUSH_SECONDS = 2.0

HistoryFetch = Callable[[str, datetime, datetime], list]


def resolve_dsn() -> str:
    """Build the admin DSN at runtime; never log the result."""
    env = os.getenv("AYUMI_DATABASE_URL")
    if env:
        return env
    text = Path(CREDENTIAL_FILE).read_text(encoding="utf-8")
    for line in text.splitlines():
        name, _, password = line.partition(":")
        if name.strip() == "ayumi_admin":
            return (
                "host=%s port=%s dbname=%s user=ayumi_admin password=%s"
                % (DB_HOST, DB_PORT, DB_NAME, password.strip())
            )
    raise RuntimeError("ayumi_admin credentials not found in " + CREDENTIAL_FILE)


class OpsAlerter:
    """Append-only JSONL ops alerts (data/ops pattern)."""

    def __init__(self, path="data/ops/ctrader_collector_alerts.jsonl"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def alert(self, kind, detail):
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "feed": FEED_LABEL,
            "kind": kind,
            **detail,
        }
        with self._lock:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")


class CollectorStore:
    """Thin PostgreSQL write layer for the collector.

    'connect' is injectable so tests can run fully offline.
    """

    def __init__(self, connect=None, alerter=None):
        self._connect = connect or self._default_connect
        self.alerter = alerter or OpsAlerter()
        self._local = threading.local()
        self._symbol_ids = {}
        self._symbol_lock = threading.Lock()
        self.write_errors = 0

    @staticmethod
    def _default_connect():
        import psycopg2  # lazy: imported only where the collector really runs

        return psycopg2.connect(resolve_dsn())

    def conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None or conn.closed:
            conn = self._connect()
            self._local.conn = conn
        return conn

    def _execute(self, sql, rows=None):
        try:
            with self.conn().cursor() as cur:
                if rows:
                    cur.executemany(sql, rows)
                else:
                    cur.execute(sql)
            self.conn().commit()
            self.write_errors = 0
        except Exception as exc:
            self.write_errors += 1
            self.alerter.alert(
                "write_failure", {"error": type(exc).__name__}
            )
            logger.error("collector write failed: %s", type(exc).__name__)
            try:
                self.conn().rollback()
            except Exception:
                self._local.conn = None

    def symbol_id(self, symbol):
        with self._symbol_lock:
            if symbol in self._symbol_ids:
                return self._symbol_ids[symbol]
        try:
            with self.conn().cursor() as cur:
                cur.execute(
                    "SELECT symbol_id FROM instruments WHERE symbol = %s",
                    (symbol,),
                )
                row = cur.fetchone()
        except Exception as exc:
            logger.error("symbol lookup failed: %s", type(exc).__name__)
            return None
        sid = row[0] if row else None
        with self._symbol_lock:
            self._symbol_ids[symbol] = sid
        return sid

    def write_ticks(self, rows):
        self._execute(
            "INSERT INTO ticks_raw (symbol_id, ts_utc, bid, ask, last, volume, source) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            rows,
        )

    def upsert_bars(self, rows):
        self._execute(
            "INSERT INTO bars (symbol_id, timeframe, ts_utc, o, h, l, c, volume, source, quality_flags) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (symbol_id, timeframe, ts_utc) DO UPDATE SET "
            "o=EXCLUDED.o, h=EXCLUDED.h, l=EXCLUDED.l, c=EXCLUDED.c, "
            "volume=EXCLUDED.volume, source=EXCLUDED.source, "
            "quality_flags=EXCLUDED.quality_flags",
            rows,
        )

    def last_bar_ts(self, symbol_id, timeframe):
        try:
            with self.conn().cursor() as cur:
                cur.execute(
                    "SELECT max(ts_utc) FROM bars WHERE symbol_id=%s AND timeframe=%s",
                    (symbol_id, timeframe),
                )
                return cur.fetchone()[0]
        except Exception as exc:
            logger.error("last_bar_ts failed: %s", type(exc).__name__)
            return None

    def heartbeat(self, last_tick_ts, last_bar_ts, status):
        self._execute(
            "INSERT INTO collection_health (feed, last_tick_ts, last_bar_ts, status, updated_at) "
            "VALUES (%s, %s, %s, %s, now()) "
            "ON CONFLICT (feed) DO UPDATE SET "
            "last_tick_ts=EXCLUDED.last_tick_ts, last_bar_ts=EXCLUDED.last_bar_ts, "
            "status=EXCLUDED.status, updated_at=now()",
            [(FEED_LABEL, last_tick_ts, last_bar_ts, status)],
        )

    def log_backfill(self, symbol_id, timeframe, range_start, range_end, status, source, row_counts):
        self._execute(
            "INSERT INTO backfill_log (symbol_id, timeframe, range_start, range_end, status, source, row_counts) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [(symbol_id, timeframe, range_start, range_end, status, source, json.dumps(row_counts))],
        )


class M1Aggregator:
    """Aggregate ticks into closed M1 bars (mid-price OHLCV)."""

    def __init__(self):
        self._buckets = {}

    def add_tick(self, symbol, bid, ask, ts):
        """Return a closed M1 bar dict when the tick crosses a minute boundary."""
        bucket_ts = ts.replace(second=0, microsecond=0)
        key = (symbol, bucket_ts)
        mid = (bid + ask) / 2.0
        closed = None
        for k in [k for k in self._buckets if k[0] == symbol and k[1] < bucket_ts]:
            closed = self._buckets.pop(k)
        b = self._buckets.setdefault(
            key,
            {"symbol": symbol, "timeframe": "M1", "ts": bucket_ts,
             "o": mid, "h": mid, "l": mid, "c": mid, "volume": 0.0, "ticks": 0},
        )
        b["h"] = max(b["h"], mid)
        b["l"] = min(b["l"], mid)
        b["c"] = mid
        b["volume"] += 1
        b["ticks"] += 1
        return closed


TF_SECONDS = {"M5": 300, "M15": 900, "H1": 3600}


class RollupAggregator:
    """Fold closed M1 bars into M5/M15/H1 buckets; emit on bucket close."""

    def __init__(self, timeframes=None):
        self.timeframes = timeframes or {
            k: v for k, v in DEFAULT_TIMEFRAMES.items() if k != "M1"
        }
        self._buckets = {}

    def add_m1(self, bar):
        closed = []
        for tf, minutes in self.timeframes.items():
            step_min = minutes
            base = bar["ts"].replace(
                minute=(bar["ts"].minute // step_min) * step_min,
                second=0, microsecond=0,
            )
            key = (bar["symbol"], tf, base)
            b = self._buckets.setdefault(
                key,
                {"symbol": bar["symbol"], "timeframe": tf, "ts": base,
                 "o": bar["o"], "h": bar["h"], "l": bar["l"], "c": bar["c"],
                 "volume": 0.0},
            )
            b["h"] = max(b["h"], bar["h"])
            b["l"] = min(b["l"], bar["l"])
            b["c"] = bar["c"]
            b["volume"] += bar["volume"]
            if bar["ts"] + timedelta(minutes=1) >= base + timedelta(minutes=step_min):
                self._buckets.pop(key)
                closed.append(b)
        return closed


class SequentialBackfillQueue:
    """Sequential historical pulls over the SHARED connection only.

    'history_fetch(symbol, start, end)' is injected by the owner wiring:
    it must issue the historical tick request via the existing session's
    client and return [{'ts', 'bid', 'ask', ...}] rows. No code path here
    opens a connection. Requests are processed strictly one at a time.
    """

    def __init__(self, store, history_fetch=None):
        self.store = store
        self.history_fetch = history_fetch
        self._q = queue.Queue()
        self._thread = None
        self._stop = threading.Event()

    def enqueue(self, symbol, timeframe, range_start, range_end, source="gap-detection"):
        self._q.put((symbol, timeframe, range_start, range_end, source))

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name="ctrader-backfill", daemon=True
            )
            self._thread.start()

    def stop(self):
        self._stop.set()
        self._q.put(None)

    def _run(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            symbol, timeframe, start, end, source = item
            try:
                self._pull(symbol, timeframe, start, end, source)
            except Exception as exc:
                logger.error(
                    "backfill %s %s failed: %s", symbol, timeframe, type(exc).__name__
                )
                try:
                    sid = self.store.symbol_id(symbol)
                    if sid is not None:
                        self.store.log_backfill(
                            sid, timeframe, start, end, "failed", source,
                            {"error": type(exc).__name__},
                        )
                except Exception:
                    pass

    def _pull(self, symbol, timeframe, start, end, source):
        sid = self.store.symbol_id(symbol)
        if sid is None:
            logger.warning("backfill skip %s: no instrument row", symbol)
            return
        if self.history_fetch is None:
            self.store.log_backfill(
                sid, timeframe, start, end, "pending-no-shared-fetch", source, {}
            )
            return
        # Depth probe and pull are the same sequential call; record the
        # ACTUAL range the API returned, never assume unlimited depth.
        ticks = self.history_fetch(symbol, start, end) or []
        actual_start = min((t["ts"] for t in ticks), default=start)
        actual_end = max((t["ts"] for t in ticks), default=end)
        if ticks:
            self.store.write_ticks([
                (sid, t["ts"], t.get("bid"), t.get("ask"), t.get("last"),
                 t.get("volume", 0), "tick-backfill")
                for t in ticks
            ])
        self.store.log_backfill(
            sid, timeframe, actual_start, actual_end, "done", source,
            {
                "returned_ticks": len(ticks),
                "tick_coverage_start": actual_start.isoformat(),
            },
        )


class HeartbeatThread:
    """collection_health upsert every 30 s with stall alerting."""

    def __init__(self, store, alerter, interval=HEARTBEAT_INTERVAL_SECONDS):
        self.store = store
        self.alerter = alerter
        self.interval = interval
        self.last_tick_ts = None
        self.last_bar_ts = None
        self._stop = threading.Event()
        self._thread = None
        self._stall_alerted = False

    def record_tick(self, ts):
        self.last_tick_ts = ts
        self._stall_alerted = False

    def record_bar(self, ts):
        self.last_bar_ts = ts

    def start(self):
        self._thread = threading.Thread(
            target=self._run, name="ctrader-heartbeat", daemon=True
        )
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.wait(self.interval):
            status = "ok"
            if self.last_tick_ts is not None:
                age = (datetime.now(timezone.utc) - self.last_tick_ts).total_seconds()
                if age > STALL_ALERT_SECONDS:
                    status = "stalled"
                    if not self._stall_alerted:
                        self.alerter.alert(
                            "feed_stall", {"last_tick_age_seconds": age}
                        )
                        self._stall_alerted = True
            try:
                self.store.heartbeat(self.last_tick_ts, self.last_bar_ts, status)
            except Exception as exc:
                logger.error("heartbeat failed: %s", type(exc).__name__)


class GapDetector:
    """On each closed bar, verify continuity vs the prior stored bar."""

    def __init__(self, store, backfill):
        self.store = store
        self.backfill = backfill
        self._last_seen = {}

    def on_bar_close(self, symbol, timeframe, ts):
        """Return True if a gap was detected (and a backfill enqueued)."""
        sid = self.store.symbol_id(symbol)
        if sid is None:
            return False
        key = (sid, timeframe)
        prev = self._last_seen.get(key)
        if prev is None:
            prev = self.store.last_bar_ts(sid, timeframe)
        self._last_seen[key] = ts
        if prev is None:
            return False
        step = TF_SECONDS.get(timeframe)
        if step is None:
            return False
        expected = prev + timedelta(seconds=step)
        if ts > expected:
            self.backfill.enqueue(symbol, timeframe, prev, ts)
            return True
        return False


class MarketDataCollector:
    """Facade: attach once to the shared feed; owns all collector threads."""

    def __init__(self, store, alerter=None, history_fetch=None, timeframes=None):
        self.alerter = alerter or store.alerter
        self.store = store
        self.m1 = M1Aggregator()
        self.rollup = RollupAggregator(timeframes=timeframes)
        self.backfill = SequentialBackfillQueue(store, history_fetch=history_fetch)
        self.gaps = GapDetector(store, self.backfill)
        self.heartbeat = HeartbeatThread(store, self.alerter)
        self._tick_buf = []
        self._buf_lock = threading.Lock()
        self._flush_stop = threading.Event()
        self._flush_thread = None

    def attach(self, feed):
        """Attach to the SHARED feed. Never creates a connection."""
        feed.add_tick_listener(self.on_tick)
        feed.add_bar_listener(self.on_bar)

    def on_tick(self, tick):
        ts = tick.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        sid = self.store.symbol_id(tick.symbol)
        if sid is not None:
            with self._buf_lock:
                self._tick_buf.append(
                    (sid, ts, tick.bid, tick.ask, None, 0.0, "live")
                )
        self.heartbeat.record_tick(ts)
        closed = self.m1.add_tick(tick.symbol, tick.bid, tick.ask, ts)
        if closed:
            self._write_bar(closed, "live", {})

    def on_bar(self, bar):
        if not getattr(bar, "is_closed", False):
            return
        ts = bar.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        self.heartbeat.record_bar(ts)
        self._write_bar(
            {"symbol": bar.symbol, "ts": ts, "o": bar.open, "h": bar.high,
             "l": bar.low, "c": bar.close, "volume": bar.volume},
            "live", {},
        )

    def on_m1_closed(self, bar):
        """Roll a closed M1 bar into M5/M15/H1 and write any closed buckets.

        Called by the owner wiring for each closed M1 (either from the
        feed's own M1 bar listener or from M1Aggregator output).
        """
        for rolled in self.rollup.add_m1(bar):
            self._write_bar(rolled, "live", {})

    def _write_bar(self, bar, source, quality_flags):
        tf = bar.get("timeframe", "M1")
        sid = self.store.symbol_id(bar["symbol"])
        if sid is None:
            return
        self.store.upsert_bars([
            (sid, tf, bar["ts"], bar["o"], bar["h"], bar["l"], bar["c"],
             bar["volume"], source, json.dumps(quality_flags))
        ])
        self.gaps.on_bar_close(bar["symbol"], tf, bar["ts"])

    def flush_ticks(self):
        with self._buf_lock:
            buf, self._tick_buf = (
                self._tick_buf[:TICK_BATCH_MAX],
                self._tick_buf[TICK_BATCH_MAX:],
            )
        if buf:
            self.store.write_ticks(buf)

    def _flush_loop(self):
        import time as _time

        while not self._flush_stop.wait(TICK_FLUSH_SECONDS):
            try:
                self.flush_ticks()
            except Exception as exc:
                logger.error("tick flush failed: %s", type(exc).__name__)

    def start(self):
        self._flush_thread = threading.Thread(
            target=self._flush_loop, name="ctrader-tick-flush", daemon=True
        )
        self._flush_thread.start()
        self.backfill.start()
        self.heartbeat.start()

    def stop(self):
        self._flush_stop.set()
        self.backfill.stop()
        self.heartbeat.stop()
        self.flush_ticks()


# ─── Backfill-only collector surface (card f96d9981) ──────────────────────
#
# Contract documented in the module docstring (section 'Backfill-only
# drain + daily double-check'). Constants and entrypoints below.
# These imports are the single sources of truth for FX weekend seams and
# timeframe arithmetic — the drain reuses the engine's own definitions
# rather than re-deriving them.
from adapters.ctrader.market_hours import is_forex_market_closed
from storage.market_duckdb_writer import timeframe_seconds

CRYPTO_SYMBOLS = frozenset({"BTCUSD", "ETHUSD"})
SECONDS_PER_DAY = 86400
#: Upper bound per trendbar request (shared-client surface, card f96d9981):
#: fetch_trendbars pins toTimestamp to NOW and serves the newest ``count``
#: periods, so one request reaches at most this many periods back. When the
#: API returns less than the requested span (depth cap), the achieved range
#: is REPORTED (capped=True) — never silently passed.
MAX_TRENDBAR_COUNT = 5000
DEFAULT_DOUBLE_CHECK_TIMEFRAMES = ("M15", "M30", "H1", "H4")  # H4 added by card efdc0d3b


def is_crypto_symbol(symbol: str) -> bool:
    """True for 24/7 crypto symbols whose gaps are judged on calendar days."""
    return symbol.strip().upper() in CRYPTO_SYMBOLS


def _align_up(ts: int, step: int) -> int:
    """Smallest bar-slot epoch >= ts (bar slots align to epoch multiples)."""
    remainder = ts % step
    return ts if remainder == 0 else ts + (step - remainder)


def calendar_dates_in_window(start_ts: int, end_ts: int) -> list:
    """UTC calendar dates touched by [start_ts, end_ts], ascending."""
    if end_ts < start_ts:
        return []
    dates = []
    day = datetime.fromtimestamp(start_ts, tz=timezone.utc).date()
    last = datetime.fromtimestamp(end_ts, tz=timezone.utc).date()
    while day <= last:
        dates.append(day)
        day += timedelta(days=1)
    return dates


def missing_units(
    symbol: str,
    timeframe: str,
    start_ts: int,
    end_ts: int,
    existing_ts,
) -> list:
    """Expected-but-absent coverage units in [start_ts, end_ts] inclusive.

    Returns ascending (unit_start_ts, unit_end_ts) pairs.

    crypto (D6 calendar-day tolerance): one unit per UTC calendar date with
    ZERO bars in the window; FX session/weekend boundaries never gate
    crypto (a Saturday with no bars is a real crypto gap, not a seam).
    FX: one unit per OPEN-MARKET bar slot; weekend seams (Friday >=22:00Z,
    Saturday, Sunday <21:00Z — market_hours single source of truth) are
    not expected to have bars. Broker holidays are not modeled: a holiday
    slot surfaces as missing and keeps its ledger row non-terminal rather
    than silently passing.
    """
    symbol = symbol.strip().upper()
    if end_ts < start_ts:
        return []
    if is_crypto_symbol(symbol):
        missing = []
        for day in calendar_dates_in_window(start_ts, end_ts):
            midnight = int(
                datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()
            )
            next_midnight = midnight + SECONDS_PER_DAY
            if not any(midnight <= ts < next_midnight for ts in existing_ts):
                missing.append((midnight, next_midnight - 1))
        return missing
    step = timeframe_seconds(timeframe)
    missing = []
    slot = _align_up(start_ts, step)
    while slot <= end_ts:
        slot_dt = datetime.fromtimestamp(slot, tz=timezone.utc)
        if not is_forex_market_closed(slot_dt) and slot not in existing_ts:
            missing.append((slot, slot))
        slot += step
    return missing


def _coalesce_units(units, unit_step: int) -> list:
    """Merge adjacent units into ledger-friendly (start, end) windows."""
    runs = []
    for start, end in sorted(units):
        if runs and start <= runs[-1][1] + unit_step:
            runs[-1][1] = max(runs[-1][1], end)
        else:
            runs.append([start, end])
    return [(start, end) for start, end in runs]


def trendbar_window_fetch(market_client):
    """Adapt the BORROWED engine market client to the window-fetch seam.

    ``market_client`` is whatever borrow_market_client handed out (e.g. the
    OpenApiSpotFeed); its fetch_trendbars reuses the existing single
    session. This adapter NEVER authenticates and never opens a session.
    Returns bars in the window as dicts:
    {'ts', 'open', 'high', 'low', 'close', 'volume'} (epoch-second UTC).
    """

    def fetch(symbol, timeframe, start_ts, end_ts):
        step = timeframe_seconds(timeframe)
        # fetch_trendbars anchors its request at NOW (toTimestamp = now,
        # fromTimestamp = now - count x period). To reach back to start_ts
        # the count must span from NOW (not from end_ts) past the window
        # start; anything the API cannot serve simply does not come back and
        # the drain's coverage re-check surfaces it honestly.
        now_ts = int(datetime.now(timezone.utc).timestamp())
        span_slots = max(0, (now_ts - start_ts) // step)
        window_slots = max(0, (end_ts - start_ts) // step) + 1
        count = min(int(span_slots + window_slots + 2), MAX_TRENDBAR_COUNT)
        bars = market_client.fetch_trendbars(symbol, step // 60, count)
        out = []
        for bar in bars or []:
            bar_time = getattr(bar, "time", None)
            if bar_time is None:
                continue
            if bar_time.tzinfo is None:
                bar_time = bar_time.replace(tzinfo=timezone.utc)
            ts = int(bar_time.timestamp())
            if start_ts <= ts <= end_ts:
                out.append({
                    "ts": ts,
                    "open": float(getattr(bar, "open", 0.0)),
                    "high": float(getattr(bar, "high", 0.0)),
                    "low": float(getattr(bar, "low", 0.0)),
                    "close": float(getattr(bar, "close", 0.0)),
                    "volume": float(getattr(bar, "volume", 0.0) or 0.0),
                })
        return out

    return fetch


class GapLedgerDrainer:
    """Backfill-only pickup of the engine's gap_ledger (Rin L3 semantics).

    ``writer`` is the engine's MarketDuckDbWriter (all writes go through
    its single-writer lock). ``fetch_bars(symbol, timeframe, start_ts,
    end_ts)`` is the window-fetch seam wired from the BORROWED engine
    client (trendbar_window_fetch); when it is None the drain still runs
    its pickup pass — covered rows are superseded, uncovered rows are
    honestly reported pending instead of silently passing.
    """

    def __init__(self, writer, fetch_bars=None):
        self.writer = writer
        self.fetch_bars = fetch_bars

    def drain_pending(self) -> dict:
        """Run one pickup pass over NON-TERMINAL rows; returns a report dict.

        Both 'pending' and 'partial' rows re-enter the drain: a row left
        'partial' by the history depth cap is re-examined on every pass and
        reaches a terminal status (superseded/resolved) once bars cover its
        window. Terminal rows are never picked up again (r1 F-MED-1).
        """
        report = {
            "examined": 0, "superseded": 0, "resolved": 0,
            "partial": 0, "pending": 0, "rows": [],
        }
        for row in self.writer.gap_rows(statuses=("pending", "partial")):
            outcome = self._drain_row(row)
            report["examined"] += 1
            report[outcome["status"]] += 1
            if len(report["rows"]) < 200:
                report["rows"].append(outcome)
        return report

    def _drain_row(self, row: dict) -> dict:
        symbol = str(row["symbol"]).strip().upper()
        timeframe = str(row["timeframe"]).strip().upper()
        gap_start = int(row["gap_start_ts"])
        gap_end = int(row["gap_end_ts"])
        base = {
            "symbol": symbol, "timeframe": timeframe,
            "gap_start_ts": gap_start, "gap_end_ts": gap_end,
            "reason": row.get("reason"),
        }
        # drain_pending picks up 'pending' AND 'partial' rows (a depth-cap
        # partial re-enters on a later pass); terminal rows never match
        # these transitions.
        transition_from = ("pending", "partial")

        # Rin L3 FIRST: already-covered ranges are superseded, never
        # re-backfilled — live/late bars resolving a ledgered gap must
        # transition the row, not trigger a redundant pull.
        existing = self.writer.bar_timestamps(symbol, timeframe, gap_start, gap_end)
        if not missing_units(symbol, timeframe, gap_start, gap_end, existing):
            self.writer.set_gap_status(
                symbol, timeframe, gap_start, gap_end, "superseded",
                from_statuses=transition_from,
            )
            return {**base, "status": "superseded",
                    "detail": "window already covered by stored bars"}

        if self.fetch_bars is None:
            return {**base, "status": "pending",
                    "detail": "no history fetch available (borrow not wired)"}
        try:
            bars = self.fetch_bars(symbol, timeframe, gap_start, gap_end) or []
        except Exception as exc:  # noqa: BLE001 — one bad row must not stop the drain
            return {**base, "status": "pending",
                    "detail": f"fetch-error:{type(exc).__name__}"}

        written = self.writer.upsert_backfill_bars(symbol, timeframe, bars)
        existing = self.writer.bar_timestamps(symbol, timeframe, gap_start, gap_end)
        still_missing = missing_units(symbol, timeframe, gap_start, gap_end, existing)
        if not still_missing:
            self.writer.set_gap_status(
                symbol, timeframe, gap_start, gap_end, "resolved",
                from_statuses=transition_from,
            )
            return {**base, "status": "resolved",
                    "detail": f"backfilled {written} bars"}
        if written:
            self.writer.set_gap_status(
                symbol, timeframe, gap_start, gap_end, "partial",
                from_statuses=transition_from,
            )
            return {**base, "status": "partial",
                    "detail": (
                        f"backfilled {written} bars, {len(still_missing)} coverage "
                        "units still missing (history depth cap?)"
                    )}
        return {**base, "status": "pending",
                "detail": "fetch returned no bars in window (depth cap or no data)"}


def _borrow_market_client(connection_manager=None, market_client=None,
                          borrower_id="collector-backfill"):
    """Resolve the engine-owned client via the borrow API (never a login).

    Returns (client, connection_manager_or_None); the manager is returned
    only when the client was borrowed here, so callers release exactly
    what they borrowed.
    """
    if market_client is not None:
        return market_client, None
    if connection_manager is None:
        raise ValueError(
            "no engine-owned market client available: pass connection_manager "
            "(borrow path) or market_client directly — opening an independent "
            "cTrader session is a single-writer invariant violation"
        )
    # SharedConnectionError propagates loud when the engine owns no session:
    # the caller must WAIT for the engine, never open its own login.
    return connection_manager.borrow_market_client(borrower_id), connection_manager


def run_gap_drain(writer, connection_manager=None, market_client=None,
                  borrower_id="collector-backfill") -> dict:
    """Drain the engine's gap_ledger through the engine write path.

    Borrows the engine's shared client (single-connection invariant),
    runs one GapLedgerDrainer pass, releases the borrow. ``writer`` is the
    engine's MarketDuckDbWriter. Raises SharedConnectionError when the
    engine owns no session (wait for the engine — never open a second
    cTrader login).
    """
    client, borrowed_from = _borrow_market_client(
        connection_manager, market_client, borrower_id
    )
    try:
        drainer = GapLedgerDrainer(writer, fetch_bars=trendbar_window_fetch(client))
        return drainer.drain_pending()
    finally:
        if borrowed_from is not None:
            borrowed_from.release_market_borrow(borrower_id)


def run_daily_double_check(writer, connection_manager=None, market_client=None,
                           symbols=None,
                           timeframes=DEFAULT_DOUBLE_CHECK_TIMEFRAMES,
                           lookback_days=7, now=None,
                           borrower_id="collector-double-check") -> dict:
    """Daily double-check pass.

    Sweeps the lookback window per (symbol, timeframe) for bar holes the
    live continuity path may have missed, records NEW ledger rows for them
    (reason 'daily-double-check'), then drains pending rows. Slices with
    no bars at all in-window are skipped here — total absence is new-symbol
    depth, which belongs to backfill_symbol_history. ``symbols`` defaults
    to the symbols present in the bars table (writer.known_symbols()).
    """
    moment = now or datetime.now(timezone.utc)
    end_ts = int(moment.replace(microsecond=0).timestamp())
    start_ts = end_ts - int(lookback_days * SECONDS_PER_DAY)
    universe = list(symbols) if symbols is not None else writer.known_symbols()
    # Borrow FIRST (r1 F-LOW-1): a misconfigured call must fail at the
    # borrow seam BEFORE any ledger write, and the release covers the
    # whole sweep+drain, not just the drain.
    client, borrowed_from = _borrow_market_client(
        connection_manager, market_client, borrower_id
    )
    ledgered = []
    try:
        for symbol in universe:
            for timeframe in timeframes:
                existing = writer.bar_timestamps(symbol, timeframe, start_ts, end_ts)
                if not existing:
                    continue
                crypto = is_crypto_symbol(symbol)
                unit_step = SECONDS_PER_DAY if crypto else timeframe_seconds(timeframe)
                holes = missing_units(symbol, timeframe, start_ts, end_ts, existing)
                for gap_start, gap_end in _coalesce_units(holes, unit_step):
                    if writer.record_gap(symbol, timeframe, gap_start, gap_end,
                                         reason="daily-double-check"):
                        ledgered.append({
                            "symbol": symbol, "timeframe": timeframe,
                            "gap_start_ts": gap_start, "gap_end_ts": gap_end,
                        })
        drain = GapLedgerDrainer(
            writer, fetch_bars=trendbar_window_fetch(client)
        ).drain_pending()
    finally:
        if borrowed_from is not None:
            borrowed_from.release_market_borrow(borrower_id)
    return {
        "window_start_ts": start_ts, "window_end_ts": end_ts,
        "symbols": universe, "ledgered": ledgered, "drain": drain,
    }


def backfill_symbol_history(writer, market_client, symbol,
                            timeframes=DEFAULT_DOUBLE_CHECK_TIMEFRAMES,
                            lookback_days=30, now=None) -> dict:
    """New-symbol historical backfill (e.g. BTCUSD/ETHUSD, live only since
    2026-11-15 ~16:35Z with no history yet).

    ONE request per timeframe: the shared client's fetch_trendbars pins
    toTimestamp to NOW and serves the newest ``count`` periods, so a single
    request sized to the full lookback span is the whole reach of the API —
    chunked walks would just re-pull the same newest span. The ACHIEVED
    range is reported per timeframe; ``capped: true`` + ``error`` tell the
    operator plainly when the API served less than requested. Writes go
    through the engine writer (source='backfill'), idempotent on re-run.
    """
    symbol = symbol.strip().upper()
    moment = now or datetime.now(timezone.utc)
    end_ts = int(moment.replace(microsecond=0).timestamp())
    requested_start = end_ts - int(lookback_days * SECONDS_PER_DAY)
    fetch = trendbar_window_fetch(market_client)
    per_timeframe = {}
    for timeframe in timeframes:
        step = timeframe_seconds(timeframe)
        requested_slots = (end_ts - requested_start) // step + 1
        error = None
        try:
            bars = fetch(symbol, timeframe, requested_start, end_ts) or []
        except Exception as exc:  # noqa: BLE001 — report the failure honestly
            bars, error = [], f"fetch-error:{type(exc).__name__}"
        written = writer.upsert_backfill_bars(symbol, timeframe, bars) if bars else 0
        if bars:
            achieved_min = min(int(b["ts"]) for b in bars)
            achieved_max = max(int(b["ts"]) for b in bars)
        else:
            achieved_min = achieved_max = None
        per_timeframe[timeframe] = {
            "written": written,
            "capped": achieved_min is None or achieved_min > requested_start,
            "error": error,
            "achieved_min_ts": achieved_min,
            "achieved_max_ts": achieved_max,
            "requested_start_ts": requested_start,
            "requested_end_ts": end_ts,
            "requested_slots": int(requested_slots),
        }
    return {"symbol": symbol, "timeframes": per_timeframe}
