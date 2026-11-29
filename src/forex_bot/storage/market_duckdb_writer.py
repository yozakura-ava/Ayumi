"""MarketDuckDbWriter — engine live-writer for data/ayumi_market.duckdb.

Card 8254eefb (Ayumi engine live acquisition). The trading engine owns the
single cTrader session; this writer attaches at the MarketHub bar-close
fan-out (``MarketHub.register_bar_callback``) and persists every closed bar
idempotently keyed ``(symbol, timeframe, timestamp_utc)`` — the same
upsert-on-conflict precedent as ``CollectorStore.upsert_bars``.

Tables (DuckDB, single-writer via fcntl file lock — srf/schema.py pattern):

``bars``
    symbol VARCHAR, timeframe VARCHAR ('M15'/'M30'/'H1'), timestamp_utc
    BIGINT (epoch SECONDS UTC — the unit scripts/check_bar_freshness.py
    reads), OHLCV doubles, source VARCHAR ('live'), quality_flags JSON,
    updated_at TIMESTAMPTZ. PRIMARY KEY (symbol, timeframe, timestamp_utc).

``gap_ledger``
    Rows recorded for collector pickup (card f96d9981 executes backfill;
    this writer only records): PK (symbol, timeframe, gap_start_ts,
    gap_end_ts), status 'pending', reason ('gap-detected',
    'stale-replay-refused'), detected_at TIMESTAMPTZ.

Staleness guard: a bar whose period start is older than the effective
budget at write time is REFUSED for source='live' and flagged into the
gap ledger instead — after host suspend or feed halt the writer never
silently backfills live-table rows from a stale replay buffer. Effective
budget is ``max(max_stale_age_seconds, 1.5 × bar period)`` (default floor
2h): the guard compares against the bar's PERIOD START, so a flat 2h
budget would systematically refuse every bar on supported timeframes > H1
(H4 is ~4h old at close, D1 ~24h). Legit recovery bars arrive via
collector backfill, which owns historical ranges.

Run mode (live acquisition entry, AC1/AC3 enabler)::

    PYTHONPATH=src/forex_bot python3 -m storage.market_duckdb_writer \\
        --db data/ayumi_market.duckdb \\
        --symbols EURUSD,GBPUSD,USDJPY,XAUUSD --timeframes 15,30,60,240

Credentials flow through the proven SessionLayer path (CredentialStore +
TokenLifecycle). Missing/invalid credentials fail loud BEFORE any writer
state exists (no partial writer state). Secret values are never logged.
"""

from __future__ import annotations

import argparse
from collections import deque
import fcntl
import json
import logging
import os
import queue
import shutil
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, IO, Iterable

import duckdb

logger = logging.getLogger("ayumi.storage.market_writer")

DEFAULT_DB_PATH = "data/ayumi_market.duckdb"
DEFAULT_SYMBOLS = ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")
DEFAULT_TIMEFRAMES_MIN = (15, 30, 60, 240)  # M15/M30/H1/H4 (card efdc0d3b: H4 via the bridge feed, label 240 -> 'H4')
#: Feed-halt staleness budget (checklist: newest-bar age > 2h is STALE).
DEFAULT_MAX_STALE_AGE_SECONDS = 7200.0
#: Attach-stall budget (CB2 r2, rin M2 backstop / card 003367a8): a broker
#: subscription that reports healthy but has produced NO feed event within
#: this many seconds is treated as an UNSUPPORTED-SYMBOL config fault
#: (silent zero-bar stream) → exit 2 human-required. 0 disables the guard.
DEFAULT_FEED_STALL_SECONDS = 1800.0

_BAR_DDL = """
CREATE TABLE IF NOT EXISTS bars (
    symbol        VARCHAR NOT NULL,
    timeframe     VARCHAR NOT NULL,
    timestamp_utc BIGINT NOT NULL,
    open          DOUBLE,
    high          DOUBLE,
    low           DOUBLE,
    close         DOUBLE,
    volume        DOUBLE,
    source        VARCHAR NOT NULL DEFAULT 'live',
    quality_flags VARCHAR,
    updated_at    TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY (symbol, timeframe, timestamp_utc)
)
"""

#: Rebuild target used by the legacy no-PK migration (card bf48b0ca):
#: same shape as ``_BAR_DDL`` under a temporary table name so the legacy
#: ``bars`` table can be swapped atomically.
_BARS_MIGRATED_DDL = _BAR_DDL.replace("bars (", "bars_migrated (")

_GAP_DDL = """
CREATE TABLE IF NOT EXISTS gap_ledger (
    symbol        VARCHAR NOT NULL,
    timeframe     VARCHAR NOT NULL,
    gap_start_ts  BIGINT NOT NULL,
    gap_end_ts    BIGINT NOT NULL,
    reason        VARCHAR NOT NULL,
    status        VARCHAR NOT NULL DEFAULT 'pending',
    detected_at   TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY (symbol, timeframe, gap_start_ts, gap_end_ts)
)
"""

# Single upsert statement shared by the live path (upsert_live_bar) and the
# collector backfill path (upsert_backfill_bars, card f96d9981) so both go
# through the exact same engine write surface.
_BAR_UPSERT_SQL = (
    "INSERT INTO bars (symbol, timeframe, timestamp_utc, open, high, low, "
    "close, volume, source, quality_flags) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT (symbol, timeframe, timestamp_utc) DO UPDATE SET "
    "open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low, "
    "close = EXCLUDED.close, volume = EXCLUDED.volume, "
    "source = EXCLUDED.source, quality_flags = EXCLUDED.quality_flags, "
    "updated_at = now()"
)

#: gap_ledger status vocabulary. 'pending' is the writer-recorded pickup
#: state; 'partial' is a non-terminal drain state (some of the window was
#: backfilled, some expected coverage is still absent — e.g. cTrader history
#: depth cap); 'resolved' (collector backfilled the window) and 'superseded'
#: (live/late bars already covered it before the collector ran — Rin L3,
#: card 8254eefb r1) are terminal and never re-opened.
GAP_STATUSES = ("pending", "partial", "resolved", "superseded")
GAP_TERMINAL_STATUSES = ("resolved", "superseded")

_TIMEFRAME_LABELS = {
    1: "M1", 5: "M5", 15: "M15", 30: "M30",
    60: "H1", 240: "H4", 1440: "D1",
}


def timeframe_label(minutes: int) -> str:
    """Canonical bar timeframe label (15 -> 'M15', 60 -> 'H1')."""
    try:
        return _TIMEFRAME_LABELS[int(minutes)]
    except KeyError:
        raise ValueError(f"unsupported timeframe minutes: {minutes!r}") from None


def timeframe_seconds(label: str) -> int:
    """Inverse of :func:`timeframe_label` ('M15' -> 900, 'H1' -> 3600)."""
    text = str(label).strip().upper()
    if len(text) < 2 or text[0] not in "MHD":
        raise ValueError(f"unsupported timeframe label: {label!r}")
    value = int(text[1:])
    return value * {"M": 60, "H": 3600, "D": 86400}[text[0]]


def _epoch_seconds(ts: datetime) -> int:
    """Normalize a bar timestamp to epoch seconds UTC (naive -> assume UTC)."""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return int(ts.timestamp())


def _bars_has_primary_key(db_path: Path) -> bool | None:
    """Probe the ``bars`` table's PK state via PRAGMA (read-only open).

    Returns True (modern schema), False (legacy no-PK schema), or None
    (no database file / no bars table — nothing to migrate).
    """
    if not db_path.exists():
        return None
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        tables = {
            row[0]
            for row in con.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'main'"
            ).fetchall()
        }
        if "bars" not in tables:
            return None
        cols = con.execute("PRAGMA table_info('bars')").fetchall()
        # PRAGMA table_info columns: cid, name, type, notnull, dflt, pk.
        return any(bool(row[5]) for row in cols)
    finally:
        con.close()


def _timestamped_suffix() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _copy_database_with_wal(source: Path, destination: Path) -> None:
    """Copy a database and its pending WAL as one recovery artifact."""
    shutil.copy2(source, destination)
    wal = Path(f"{source}.wal")
    if wal.exists():
        shutil.copy2(wal, Path(f"{destination}.wal"))


def _migrate_legacy_bars(db_path: Path, log: logging.Logger) -> list[str]:
    """Detect + controlled-migrate a legacy no-PK ``bars`` schema.

    Mirrors the 2026-11-15 16:35Z manual repair precedent: timestamped
    ``bars_legacy_v1`` archive copy + pre-migration backup, then an atomic
    PK rebuild (new PK table <- INSERT SELECT <- drop <- rename). Never
    silent: every step is logged loudly. Idempotent — a modern-schema DB
    (or no bars table at all) is a no-op. Only ever called on a DB the
    writer owns under the fcntl single-writer lock; NEVER against the live
    engine DB from a second process.
    """
    probe = _bars_has_primary_key(db_path)
    if probe is not False:
        return []
    suffix = _timestamped_suffix()
    archive = db_path.with_name(
        f"{db_path.stem}_bars_legacy_v1_{suffix}{db_path.suffix}"
    )
    backup = db_path.with_name(
        f"{db_path.stem}_pre_migration_{suffix}.bak{db_path.suffix}"
    )
    log.warning(
        "LEGACY bars schema detected (no PRIMARY KEY) in %s — "
        "starting controlled migration", db_path
    )
    # Archive + backup copies are taken while no write connection is open
    # (the file is quiescent under our fcntl lock), so they are consistent.
    _copy_database_with_wal(db_path, archive)
    _copy_database_with_wal(db_path, backup)
    log.warning("archived legacy DB copy: %s", archive)
    log.warning("pre-migration backup copy: %s", backup)
    con = duckdb.connect(str(db_path))
    try:
        con.execute("BEGIN TRANSACTION")
        try:
            con.execute(_BARS_MIGRATED_DDL)
            con.execute(
                "INSERT INTO bars_migrated SELECT * FROM bars"
            )
            con.execute("DROP TABLE bars")
            con.execute("ALTER TABLE bars_migrated RENAME TO bars")
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        n = con.execute("SELECT COUNT(*) FROM bars").fetchone()[0]
    finally:
        con.close()
    log.warning(
        "legacy migration complete: bars rebuilt with PRIMARY KEY "
        "(symbol, timeframe, timestamp_utc); %d rows preserved", n
    )
    return [str(archive), str(backup)]


class MarketDuckDbWriter:
    """Single-writer DuckDB store for engine-live bars + gap ledger.

    Thread-safe: one DuckDB connection guarded by a lock (bar closes arrive
    on the feed callback thread(s)); a second-process writer is refused via
    the fcntl file lock (read-only consumers like check_bar_freshness.py
    are unaffected).
    """

    def __init__(
        self,
        db_path: str | Path = DEFAULT_DB_PATH,
        *,
        max_stale_age_seconds: float = DEFAULT_MAX_STALE_AGE_SECONDS,
        allow_stale: bool = False,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_stale_age_seconds = float(max_stale_age_seconds)
        self.allow_stale = bool(allow_stale)
        self._lock = threading.Lock()
        self._feed_events: queue.Queue[tuple[str, dict]] = queue.Queue(maxsize=4096)
        # Overflow accounting is appended by the broker reader and consumed by
        # the writer loop; it must never perform DuckDB work on that thread.
        self._overflow_gap_events: deque[tuple[str, str, int, int, str]] = deque()
        self.feed_events_dropped = 0
        self._lock_label = f"writer-pid={os.getpid()}"
        self._lock_path = self.db_path.with_suffix(".lock")
        self._lock_fd: IO[str] | None = None
        self._conn: duckdb.DuckDBPyConnection | None = None
        # Per (symbol, timeframe) last written ts (epoch sec) — continuity
        # seed on resume comes from the DB itself, never in-memory state.
        self._last_ts: dict[tuple[str, str], int] = {}
        # Counters for status/ops surface.
        self.bars_written = 0
        self.gaps_recorded = 0
        self.stale_refused = 0
        self.write_errors = 0
        self._open()

    # ── lifecycle ─────────────────────────────────────────────────────────

    def _open(self) -> None:
        self._lock_fd = open(self._lock_path, "w")  # noqa: SIM115 — held for process lifetime
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._lock_fd.close()
            self._lock_fd = None
            raise RuntimeError(
                f"another writer holds {self._lock_path} (single-writer contract): {exc}"
            ) from exc
        _migrate_legacy_bars(self.db_path, logging.getLogger(__name__))
        self._conn = duckdb.connect(str(self.db_path))
        self._conn.execute(_BAR_DDL)
        self._conn.execute(_GAP_DDL)
        for symbol, timeframe, max_ts in self._conn.execute(
            "SELECT symbol, timeframe, MAX(timestamp_utc) FROM bars "
            "GROUP BY symbol, timeframe"
        ).fetchall():
            self._last_ts[(symbol, timeframe)] = int(max_ts)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None
            if self._lock_fd is not None:
                try:
                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                finally:
                    self._lock_fd.close()
                    self._lock_fd = None

    def __enter__(self) -> "MarketDuckDbWriter":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    # ── MarketHub bar-callback seam (Batch 2 wiring point) ─────────────────

    def enqueue_feed_event(self, kind: str, data: dict) -> bool:
        """Queue broker events without blocking the broker reader thread."""
        try:
            self._feed_events.put_nowait((str(kind), dict(data)))
            return True
        except queue.Full:
            self.feed_events_dropped += 1
            if str(kind) == "bar":
                self._enqueue_overflow_bar_gap(data)
            logger.error("[LiveWriter] feed event queue full; dropped newest kind=%s dropped=%d", kind, self.feed_events_dropped)
            return False

    def _enqueue_overflow_bar_gap(self, data: dict) -> None:
        rebuilt = _broker_bar_event_to_key_and_bar(data)
        if rebuilt is None:
            logger.error("[LiveWriter] dropped malformed bar cannot be gap-ledgered")
            return
        bar_key, bar = rebuilt
        symbol, _, period = bar_key.partition(":")
        try:
            ts_epoch = _epoch_seconds(bar["time"])
            timeframe = timeframe_label(int(period))
            self._overflow_gap_events.append(
                (symbol, timeframe, ts_epoch, ts_epoch,
                 "feed-queue-overflow drop-newest")
            )
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            logger.error("[LiveWriter] overflow bar gap accounting failed: %s", exc)

    def drain_feed_events(self, hub: Any, *, limit: int = 512) -> int:
        """Apply queued broker events on the writer main loop in order."""
        processed = 0
        while processed < limit:
            try:
                gap = self._overflow_gap_events.popleft()
            except IndexError:
                gap = None
            if gap is not None:
                with self._lock:
                    if self._conn is not None:
                        self._record_gap_locked(*gap)
                processed += 1
                continue
            try:
                kind, data = self._feed_events.get_nowait()
            except queue.Empty:
                break
            if kind == "tick":
                symbol = str(data.get("symbol", "")).strip().upper()
                if symbol:
                    hub.ingest_tick(_BrokerTick(data), symbol)
            elif kind == "bar":
                rebuilt = _broker_bar_event_to_key_and_bar(data)
                if rebuilt is not None:
                    self.on_bar_closed(*rebuilt)
            processed += 1
        return processed

    def on_bar_closed(self, bar_key: str, bar: dict) -> bool:
        """MarketHub callback adapter: key 'SYMBOL:period', BarBuilder bar.

        BarBuilder bar shape: {'time': datetime, 'open', 'high', 'low',
        'close', 'volume'}. Returns True when the bar was persisted.
        """
        symbol, _, period = str(bar_key).partition(":")
        return self.upsert_live_bar(
            symbol.strip().upper(),
            timeframe_label(int(period)),
            bar["time"],
            bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"],
        )

    # ── write path ─────────────────────────────────────────────────────────

    def upsert_live_bar(
        self,
        symbol: str,
        timeframe: str,
        ts: datetime,
        open_: float,
        high: float,
        low: float,
        close: float,
        volume: float,
        *,
        source: str = "live",
        quality_flags: dict | None = None,
    ) -> bool:
        """Idempotent bar write keyed (symbol, timeframe, ts).

        - Staleness guard: period-start age over budget is refused for
          live-source rows and flagged to the gap ledger (never a silent
          stale-replay backfill of the live table).
        - Continuity: a jump vs the last written bar records the missed
          window in the gap ledger for collector pickup (connection-loss
          resume without duplicate bars).
        """
        symbol = symbol.strip().upper()
        ts_epoch = _epoch_seconds(ts)
        key = (symbol, timeframe)

        with self._lock:
            if self._conn is None:
                logger.error("market writer write after close refused (%s %s)", symbol, timeframe)
                return False
            if source == "live" and not self.allow_stale:
                age = time.time() - ts_epoch
                # LOW-2 (Rin r1): ts is the bar's PERIOD START, so a flat
                # 2h budget refuses every bar on timeframes > H1 (H4 is
                # ~4h old at close, D1 ~24h). Floor the budget at 1.5
                # periods so supported-in-labels M1..D1 all stay writable
                # while the flat budget remains the H1-and-under rule.
                budget = max(
                    self.max_stale_age_seconds, 1.5 * timeframe_seconds(timeframe)
                )
                if age > budget:
                    self.stale_refused += 1
                    logger.warning(
                        "stale-replay refused symbol=%s timeframe=%s ts=%s age_s=%.0f "
                        "(budget %.0f) — gap-ledger row recorded, live table untouched",
                        symbol, timeframe, ts.isoformat(), age, budget,
                    )
                    self._record_gap_locked(
                        symbol, timeframe, ts_epoch, ts_epoch, "stale-replay-refused"
                    )
                    return False

            last = self._last_ts.get(key)
            if last is None:
                # First write for this key in this process — seed from DB so
                # a restart continues continuity instead of hiding a gap.
                row = self._conn.execute(
                    "SELECT MAX(timestamp_utc) FROM bars WHERE symbol = ? AND timeframe = ?",
                    [symbol, timeframe],
                ).fetchone()
                last = int(row[0]) if row and row[0] is not None else None

            if last is not None and ts_epoch > last:
                step = timeframe_seconds(timeframe)
                expected = last + step
                if ts_epoch > expected:
                    self._record_gap_locked(
                        symbol, timeframe, expected, ts_epoch - step, "gap-detected"
                    )

            try:
                self._conn.execute(
                    _BAR_UPSERT_SQL,
                    [
                        symbol, timeframe, ts_epoch, open_, high, low, close,
                        volume, source, json.dumps(quality_flags or {}),
                    ],
                )
            except duckdb.Error as exc:
                self.write_errors += 1
                logger.error(
                    "bar upsert failed symbol=%s timeframe=%s ts=%d: %s: %s",
                    symbol, timeframe, ts_epoch, type(exc).__name__, exc,
                )
                return False

            self.bars_written += 1
            if last is None or ts_epoch > last:
                self._last_ts[key] = ts_epoch
            return True

    # ── gap ledger ─────────────────────────────────────────────────────────

    def _record_gap_locked(
        self,
        symbol: str,
        timeframe: str,
        gap_start_ts: int,
        gap_end_ts: int,
        reason: str,
    ) -> None:
        """Insert a pending gap row (caller holds self._lock)."""
        if gap_end_ts < gap_start_ts:
            return
        try:
            self._conn.execute(
                "INSERT INTO gap_ledger (symbol, timeframe, gap_start_ts, gap_end_ts, reason) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                [symbol, timeframe, gap_start_ts, gap_end_ts, reason],
            )
            self.gaps_recorded += 1
            logger.warning(
                "gap recorded symbol=%s timeframe=%s window=[%d, %d] reason=%s "
                "(collector pickup pending)",
                symbol, timeframe, gap_start_ts, gap_end_ts, reason,
            )
        except duckdb.Error as exc:
            self.write_errors += 1
            logger.error("gap-ledger write failed: %s: %s", type(exc).__name__, exc)

    def pending_gaps(self) -> list[dict]:
        """Pending gap rows (collector pickup view; read-only)."""
        return self.gap_rows(statuses=("pending",))

    def gap_rows(self, statuses: Iterable[str] = ("pending",)) -> list[dict]:
        """Gap rows filtered by status, oldest detection first (read-only)."""
        with self._lock:
            if self._conn is None:
                return []
            placeholders = ",".join("?" for _ in statuses)
            rows = self._conn.execute(
                "SELECT symbol, timeframe, gap_start_ts, gap_end_ts, reason, status, detected_at "
                f"FROM gap_ledger WHERE status IN ({placeholders}) ORDER BY detected_at",
                [str(s) for s in statuses],
            ).fetchall()
        return [
            {
                "symbol": r[0], "timeframe": r[1],
                "gap_start_ts": r[2], "gap_end_ts": r[3],
                "reason": r[4], "status": r[5],
                "detected_at": r[6].isoformat() if r[6] else None,
            }
            for r in rows
        ]

    # ── collector backfill support (card f96d9981) ─────────────────────────
    #
    # The backfill-only collector (gap_ledger drain, new-symbol history,
    # daily double-check) writes ONLY through these methods so every bar
    # write stays on the engine's single-writer lock + connection. No
    # out-of-band DuckDB connection is ever opened for writes.

    def record_gap(
        self,
        symbol: str,
        timeframe: str,
        gap_start_ts: int,
        gap_end_ts: int,
        reason: str = "gap-detected",
    ) -> bool:
        """Public ledger write (e.g. the daily double-check pass).

        Returns True when a NEW pending row was recorded (existing rows are
        left untouched — PK dedupe via ON CONFLICT DO NOTHING).
        """
        symbol = symbol.strip().upper()
        with self._lock:
            if self._conn is None:
                return False
            # Dedupe BEFORE insert: _record_gap_locked bumps the counter on
            # every call (including ON CONFLICT no-ops), so the public
            # "was this NEW" answer needs its own existence check.
            row = self._conn.execute(
                "SELECT count(*) FROM gap_ledger WHERE symbol = ? AND timeframe = ? "
                "AND gap_start_ts = ? AND gap_end_ts = ?",
                [symbol, timeframe, int(gap_start_ts), int(gap_end_ts)],
            ).fetchone()
            if row and int(row[0]) > 0:
                return False
            self._record_gap_locked(
                symbol, timeframe, int(gap_start_ts), int(gap_end_ts), reason
            )
            return True

    def set_gap_status(
        self,
        symbol: str,
        timeframe: str,
        gap_start_ts: int,
        gap_end_ts: int,
        status: str,
        *,
        from_statuses: Iterable[str] = ("pending",),
    ) -> bool:
        """Transition a gap row's status; True when a row changed.

        Only rows currently in ``from_statuses`` (default: pending) move.
        Terminal rows ('resolved'/'superseded') are never re-opened — a
        drain re-run against them is a no-op, which makes the whole pickup
        pass idempotent.
        """
        if status not in GAP_STATUSES:
            raise ValueError(f"unknown gap status: {status!r} (allowed: {GAP_STATUSES})")
        symbol = symbol.strip().upper()
        from_list = [str(s) for s in from_statuses]
        placeholders = ",".join("?" for _ in from_list)
        params = [status, symbol, timeframe, int(gap_start_ts), int(gap_end_ts)]
        with self._lock:
            if self._conn is None:
                return False
            row = self._conn.execute(
                f"SELECT count(*) FROM gap_ledger WHERE symbol = ? AND timeframe = ? "
                f"AND gap_start_ts = ? AND gap_end_ts = ? AND status IN ({placeholders})",
                params[1:] + from_list,
            ).fetchone()
            if not row or int(row[0]) == 0:
                return False
            self._conn.execute(
                "UPDATE gap_ledger SET status = ? WHERE symbol = ? AND timeframe = ? "
                "AND gap_start_ts = ? AND gap_end_ts = ? "
                f"AND status IN ({placeholders})",
                params + from_list,
            )
            return True

    def bar_timestamps(
        self, symbol: str, timeframe: str, start_ts: int, end_ts: int
    ) -> set[int]:
        """Bar period-start epochs for a slice (coverage checks; read-only)."""
        with self._lock:
            if self._conn is None:
                return set()
            rows = self._conn.execute(
                "SELECT timestamp_utc FROM bars WHERE symbol = ? AND timeframe = ? "
                "AND timestamp_utc BETWEEN ? AND ?",
                [symbol.strip().upper(), timeframe, int(start_ts), int(end_ts)],
            ).fetchall()
        return {int(r[0]) for r in rows}

    def bar_range(self, symbol: str, timeframe: str) -> tuple[int | None, int | None]:
        """(min, max) bar timestamp for a slice; (None, None) when empty."""
        with self._lock:
            if self._conn is None:
                return (None, None)
            row = self._conn.execute(
                "SELECT MIN(timestamp_utc), MAX(timestamp_utc) FROM bars "
                "WHERE symbol = ? AND timeframe = ?",
                [symbol.strip().upper(), timeframe],
            ).fetchone()
        if not row:
            return (None, None)
        return (int(row[0]) if row[0] is not None else None,
                int(row[1]) if row[1] is not None else None)

    def known_symbols(self) -> list[str]:
        """Distinct symbols present in bars (sweep universes; read-only)."""
        with self._lock:
            if self._conn is None:
                return []
            rows = self._conn.execute(
                "SELECT DISTINCT symbol FROM bars ORDER BY symbol"
            ).fetchall()
        return [r[0] for r in rows]

    def upsert_backfill_bars(
        self, symbol: str, timeframe: str, bars: Iterable[dict]
    ) -> int:
        """Write historical bars through the engine write path (source='backfill').

        ``bars`` items: {'ts', 'open', 'high', 'low', 'close', 'volume'} with
        epoch-second UTC period-start ``ts``. Differences vs the live path,
        both deliberate:
        - the staleness guard does NOT apply (that guard exists to refuse
          STALE LIVE replay, never historical backfill),
        - continuity gap recording does NOT run (the drain owns its ledger
          row; a depth-capped fetch is surfaced via the row's 'partial'
          status, not by opening new ledger rows).
        Returns the number of rows written (idempotent upsert; a re-pull of
        the same window overwrites identical keys, not duplicates).
        """
        symbol = symbol.strip().upper()
        rows = [
            [
                symbol, timeframe, int(b["ts"]),
                float(b.get("open", 0.0)), float(b.get("high", 0.0)),
                float(b.get("low", 0.0)), float(b.get("close", 0.0)),
                float(b.get("volume", 0.0) or 0.0),
                "backfill", json.dumps({"backfill": True}),
            ]
            for b in bars
        ]
        if not rows:
            return 0
        with self._lock:
            if self._conn is None:
                return 0
            self._conn.executemany(_BAR_UPSERT_SQL, rows)
            max_ts = max(int(r[2]) for r in rows)
            key = (symbol, timeframe)
            # Keep live-path continuity state truthful: backfill must move
            # the tip forward when it extends beyond the live tip (new-symbol
            # history), and never backwards (old-window fills).
            if max_ts > self._last_ts.get(key, -1):
                self._last_ts[key] = max_ts
            self.bars_written += len(rows)
            return len(rows)

    # ── status surface ─────────────────────────────────────────────────────

    def freshness(self, symbols: Iterable[str] | None = None) -> dict:
        """Per (symbol, timeframe) newest-bar age; never parks heartbeat."""
        if not self._lock.acquire(timeout=0.25):
            logger.error("[LiveWriter] freshness lock timeout operation=freshness holder=%s", self._lock_label)
            return {"_lock_timeout": True}
        try:
            if self._conn is None:
                return {}
            rows = self._conn.execute(
                "SELECT symbol, timeframe, MAX(timestamp_utc) FROM bars "
                "GROUP BY symbol, timeframe"
            ).fetchall()
        finally:
            self._lock.release()
        wanted = {s.upper() for s in symbols} if symbols else None
        now = time.time()
        out: dict = {}
        for symbol, timeframe, max_ts in rows:
            if wanted is not None and symbol not in wanted:
                continue
            out[f"{symbol}:{timeframe}"] = None if max_ts is None else round(now - int(max_ts), 1)
        return out

    def m5_close_age(self, symbols: Iterable[str] | None = None) -> dict:
        """Per-symbol newest M5 bar age as TIME-SINCE-CLOSE (card 5bc7e9dd).

        beaea2e7 measurement correction: ``freshness()`` compares against the
        bar's PERIOD START (open label), so a healthy M5 stream sawtooths
        300-605s and a stalled feed looks intermittently 'fresh'. This
        surface emits ``now - (bar_open + period)`` per symbol — the honest
        close-age. A symbol with no M5 bar at all maps to ``None``.
        """
        m5_period_s = timeframe_seconds("M5")
        if not self._lock.acquire(timeout=0.25):
            logger.error("[LiveWriter] close-age lock timeout operation=m5_close_age holder=%s", self._lock_label)
            return {"_lock_timeout": True}
        try:
            if self._conn is None:
                return {}
            rows = dict(
                self._conn.execute(
                    "SELECT symbol, MAX(timestamp_utc) FROM bars "
                    "WHERE timeframe = 'M5' GROUP BY symbol"
                ).fetchall()
            )
        finally:
            self._lock.release()
        wanted = {s.upper() for s in symbols} if symbols else set(rows)
        now = time.time()
        out: dict = {}
        for symbol in sorted(wanted):
            max_ts = rows.get(symbol)
            if max_ts is None:
                out[symbol] = None
            else:
                close_epoch = int(max_ts) + m5_period_s
                out[symbol] = {
                    "close_epoch": close_epoch,
                    "close_age_s": round(now - close_epoch, 1),
                }
        return out

    def stats(self) -> dict:
        return {
            "db": str(self.db_path),
            "bars_written": self.bars_written,
            "gaps_recorded": self.gaps_recorded,
            "stale_refused": self.stale_refused,
            "write_errors": self.write_errors,
        }


# ── run mode: engine live acquisition (AC1/AC3 enabler) ──────────────────────

# Card 5bc7e9dd — honest feed-state signal. Constants align by import to the
# shared sustained-clean predicate module (scripts/rsi_v2/clean_boundary.py,
# card 217e0657); the value-duplicated fallback below is the documented drift
# surface if the import path is unavailable in a deployment layout.
try:
    from scripts.rsi_v2.clean_boundary import (  # type: ignore[no-redef]
        MAX_FRESHNESS_SECONDS,
        ON_SCHEDULE_TOLERANCE_SECONDS,
        REQUIRED_ON_SCHEDULE_CLOSES,
        SUSTAIN_MINUTES,
        M5_BOUNDARY_SECONDS,
    )
except ImportError:  # pragma: no cover — fallback layout only
    MAX_FRESHNESS_SECONDS = 330
    SUSTAIN_MINUTES = 30
    ON_SCHEDULE_TOLERANCE_SECONDS = 30
    REQUIRED_ON_SCHEDULE_CLOSES = 2
    M5_BOUNDARY_SECONDS = 300


def _close_ages_log_view(close_ages: dict) -> dict:
    """Heartbeat log view of per-symbol close ages.

    Tolerates non-entry values: the ``_lock_timeout`` sentinel (a bool) and
    ``None`` (symbol with no M5 bar) both map to ``None`` instead of raising
    TypeError inside the heartbeat loop (r1 MEDIUM-1).
    """
    return {
        s: (e if isinstance(e, dict) else {}).get("close_age_s")
        for s, e in close_ages.items()
    }


def _longest_consecutive_slots(close_epochs: list[float]) -> int:
    """Longest run of consecutive M5 boundary slots among the given closes
    (same slot counts once — mirrors clean_boundary)."""
    slots = sorted({int(ts // M5_BOUNDARY_SECONDS) for ts in close_epochs})
    if not slots:
        return 0
    best = run = 1
    for a, b in zip(slots, slots[1:], strict=False):
        run = run + 1 if b == a + 1 else 1
        best = max(best, run)
    return best


class FeedStateTracker:
    """Sustained per-symbol M5 freshness predicate over heartbeat
    observations (card 5bc7e9dd; council amendments round-1 Nora, round-2
    Kaito/Rei/Mika/Liora/Sora, round-3 Emi).

    A symbol is FRESH only when, across the retained observation window:
    every reading's close-age <= MAX_FRESHNESS_SECONDS, the clean span is
    >= SUSTAIN_MINUTES, and >= REQUIRED_ON_SCHEDULE_CLOSES consecutive
    on-schedule M5 closes are present (burst-defeating floor — a single
    sub-330s reading after a long gap never flips state to healthy).

    Tri-state output distinguishes healthy / connected_but_stalled (the
    beaea2e7 failure mode) / disconnected. Pure timestamp math: inject
    ``now`` for deterministic tests.
    """

    STATE_HEALTHY = "healthy"
    STATE_STALLED = "connected_but_stalled"
    STATE_DISCONNECTED = "disconnected"

    #: retained observation window (covers the sustain floor plus breach
    #: history; readings older than this are pruned).
    WINDOW_SECONDS = 2 * 3600

    def __init__(
        self,
        *,
        sustain_seconds: float = SUSTAIN_MINUTES * 60,
        max_freshness_seconds: float = MAX_FRESHNESS_SECONDS,
        required_on_schedule_closes: int = REQUIRED_ON_SCHEDULE_CLOSES,
    ) -> None:
        self._sustain_seconds = sustain_seconds
        self._max_freshness_s = max_freshness_seconds
        self._required_closes = required_on_schedule_closes
        self._readings: dict[str, list[tuple[float, float | None]]] = {}
        self._started_at: float | None = None
        #: wall-clock of the last observation where EVERY tracked symbol
        #: was instantaneously fresh (close-age <= budget, bar present).
        self._last_all_fresh_at: float | None = None

    def observe(self, now: float, m5_close: dict) -> None:
        """Record one heartbeat observation.

        ``m5_close`` maps symbol -> {"close_epoch": float,
        "close_age_s": float} (from ``LiveWriter.m5_close_age``) or None
        when the symbol has no M5 bar.
        """
        if self._started_at is None:
            self._started_at = now
        for symbol in sorted(m5_close):
            entry = m5_close[symbol]
            close_epoch = None if entry is None else float(entry["close_epoch"])
            self._readings.setdefault(symbol, []).append((now, close_epoch))
            cutoff = now - self.WINDOW_SECONDS
            readings = self._readings[symbol]
            while readings and readings[0][0] < cutoff:
                readings.pop(0)
        all_fresh = bool(m5_close) and all(
            entry is not None
            and float(entry["close_age_s"]) <= self._max_freshness_s
            for entry in m5_close.values()
        )
        if all_fresh:
            self._last_all_fresh_at = now

    def _symbol_ok(self, symbol: str, now: float) -> tuple[bool, list[str]]:
        readings = self._readings.get(symbol, [])
        if not readings:
            return False, ["no observations"]
        missing = [ts for ts, close in readings if close is None]
        if missing:
            return False, [f"no M5 bar observed at {len(missing)} reading(s)"]
        closes: list[float] = []
        for _, close in readings:
            if close is None:  # narrowed above; kept for type-narrowing
                return False, ["no M5 bar observed"]
            closes.append(close)
        breaches = [
            (ts, close) for (ts, _), close in zip(readings, closes, strict=True)
            if ts - close > self._max_freshness_s
        ]
        if breaches:
            worst_age = max(
                ts - close for (ts, _), close in zip(readings, closes, strict=True)
            )
            return False, [
                f"close-age breached {self._max_freshness_s:.0f}s ceiling "
                f"at {len(breaches)} reading(s); worst close-age {worst_age:.0f}s"
            ]
        span = readings[-1][0] - readings[0][0]
        if span < self._sustain_seconds:
            return False, [
                f"clean span {span / 60:.1f}min < required "
                f"{self._sustain_seconds / 60:.0f}min"
            ]
        consecutive = _longest_consecutive_slots(closes)
        if consecutive < self._required_closes:
            return False, [
                f"only {consecutive} consecutive on-schedule M5 close(s) — "
                f"burst-defeating floor requires {self._required_closes}"
            ]
        return True, []

    def state(self, *, connected: bool, now: float | None = None) -> dict:
        """Evaluate the tri-state feed signal. Deterministic given ``now``."""
        if now is None:
            now = time.time()
        verdicts: dict[str, tuple[bool, list[str]]] = {
            symbol: self._symbol_ok(symbol, now)
            for symbol in sorted(self._readings)
        }
        refused = {
            symbol: reasons for symbol, (ok, reasons) in verdicts.items() if not ok
        }
        stale_symbols: dict[str, dict] = {}
        for symbol, (ok, _reasons) in verdicts.items():
            if ok:
                continue
            readings = self._readings.get(symbol, [])
            last = readings[-1] if readings else None
            age = None if not last or last[1] is None else round(now - last[1], 1)
            stale_symbols[symbol] = {"close_age_s": age, "reasons": refused[symbol]}
        if not connected:
            state = self.STATE_DISCONNECTED
        elif refused:
            state = self.STATE_STALLED
        else:
            state = self.STATE_HEALTHY
        if self._last_all_fresh_at is not None:
            stale_s = max(0.0, now - self._last_all_fresh_at)
        elif self._started_at is not None:
            stale_s = max(0.0, now - self._started_at)
        else:
            stale_s = 0.0
        return {
            "feed_state": state,
            # feed_ok requires at least one observed symbol: an empty
        # observation set (e.g. _conn is None) is NOT a healthy feed (r1
        # LOW-1 — vacuous-healthy refusal).
        "feed_ok": state == self.STATE_HEALTHY and len(verdicts) > 0,
            "connected": connected,
            "stale_symbols": stale_symbols,
            "stale_s": stale_s,
            "symbols_ok": sum(1 for ok, _ in verdicts.values() if ok),
            "symbols_total": len(verdicts),
        }


def _outage_exit_due(disconnect_since: float | None, now: float,
                     budget_s: float) -> bool:
    """Disconnect-outage exit test (card 5bc7e9dd): kept INSTANTANEOUS and
    connection-based — circuit-breaker trip latency is unchanged by the
    sustained feed-state predicate."""
    return disconnect_since is not None and (now - disconnect_since) > budget_s


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="storage.market_duckdb_writer",
        description=(
            "Engine live bar acquisition (CB2): subscribes to the cTrader "
            "connection broker's feed IPC as a CLIENT — it never opens a "
            "cTrader session — and writes closed bars idempotently to the "
            "DuckDB market store, recording gap-ledger rows for collector "
            "pickup."
        ),
    )
    p.add_argument("--db", default=DEFAULT_DB_PATH, help="DuckDB target (default: %(default)s)")
    p.add_argument(
        "--symbols", default=",".join(DEFAULT_SYMBOLS),
        help="Comma-separated symbols (default: %(default)s)",
    )
    p.add_argument(
        "--timeframes", default=",".join(str(t) for t in DEFAULT_TIMEFRAMES_MIN),
        help="Comma-separated timeframe minutes (default: %(default)s)",
    )
    p.add_argument("--mode", default="demo", choices=("demo", "paper"), help="Session mode")
    p.add_argument("--host", default=None, help="cTrader host (default: $CTRADER_HOST or demo)")
    p.add_argument("--port", type=int, default=5035, help="cTrader port (default: %(default)s)")
    p.add_argument(
        "--max-stale-age-seconds", type=float, default=DEFAULT_MAX_STALE_AGE_SECONDS,
        help="Live-write staleness budget in seconds; effective budget is "
        "max(this, 1.5 x bar period) so timeframes > H1 stay writable "
        "(default: %(default)s)",
    )
    p.add_argument(
        "--feed-stall-seconds", type=float, default=DEFAULT_FEED_STALL_SECONDS,
        help="Attach-stall budget: exit 2 (human-required) when an "
        "acknowledged subscription produces NO feed event within this many "
        "seconds (likely unsupported symbol — card 003367a8). Disarms "
        "permanently after the first event. 0 disables (default: %(default)s)",
    )
    p.add_argument(
        "--heartbeat-seconds", type=float, default=30.0,
        help="Status log cadence (default: %(default)s)",
    )
    return p


def _attach_stall_expired(
    subscribed_at: float, last_event_at: float, budget_s: float,
    *, now: float | None = None,
) -> bool:
    """True when an ACKNOWLEDGED subscription has never produced a feed
    event within ``budget_s`` of subscribing (attach never verified — the
    silent-zero-bar failure mode card 003367a8 guarded against; CB2 r2 rin
    M2 backstop for broker-side attach verification).

    Once ANY event arrived (``last_event_at > subscribed_at``) the guard is
    PERMANENTLY disarmed: attach is proven, and mid-run stalls belong to
    the disconnect/outage budget (exit 3 transient), not to this config
    check — otherwise market-closed weekends would page a human.
    """
    if last_event_at > subscribed_at:
        return False
    now_s = time.time() if now is None else now
    return (now_s - subscribed_at) > budget_s


def _missing_broker_symbols(feed: Any, symbols: tuple[str, ...]) -> list[str]:
    """Configured symbols the broker feed did NOT actually subscribe.

    Empirical availability check (card 003367a8, Owner correction
    2026-11-15T15:47:26Z): after ``feed.start(auto_subscribe=...)``, every
    configured symbol must be present in the feed's live subscription set.
    A symbol absent from it is unsupported/invalid for the account — it
    must fail loudly at attach instead of silently writing zero bars
    forever. A feed without the accessor cannot be verified, which is
    itself reported as a missing-verification failure (never silent).
    """
    getter = getattr(feed, "subscribed_symbol_names", None)
    if not callable(getter):
        return list(symbols)
    subscribed = getter()
    return [s for s in symbols if s not in subscribed]


def _run_boot_maintenance(writer, connection_manager) -> None:
    """One-shot boot maintenance pass (card 8a13ef0c; AYUMI_BOOT_MAINTENANCE=1).

    Post-soak ops hook: drains non-terminal gap_ledger rows and pulls
    BTCUSD/ETHUSD calendar-day history through the BORROWED engine client
    (borrow API only — never a second cTrader session, Owner ruling
    2026-11-15T13:21Z). Every phase self-skips on a cheap store check when
    there is no work (ledger terminal / history depth already reached),
    so ordinary restarts without work borrow nothing — weekend idle
    exit-3 cycles stay zero-borrow no-ops. Failures are logged loudly and
    NEVER block live acquisition.
    """
    try:
        from adapters.ctrader.collector import (
            DEFAULT_DOUBLE_CHECK_TIMEFRAMES,
            backfill_symbol_history,
            run_gap_drain,
        )
    except Exception as exc:  # pragma: no cover — import guard
        logger.error(
            "[LiveWriter] boot maintenance: collector import failed: %s", exc
        )
        return

    # 1) gap_ledger drain — borrow only when non-terminal rows exist.
    if writer.gap_rows(statuses=("pending", "partial")):
        try:
            report = run_gap_drain(writer, connection_manager)
            compact = {k: v for k, v in report.items() if k != "rows"}
            logger.info(
                "[LiveWriter] boot maintenance: gap drain %s",
                json.dumps(compact, default=str),
            )
        except Exception as exc:  # noqa: BLE001 — maintenance must not kill live
            logger.error(
                "[LiveWriter] boot maintenance: gap drain FAILED "
                "(live acquisition continues): %s",
                exc,
            )
    else:
        logger.info(
            "[LiveWriter] boot maintenance: gap_ledger has no non-terminal "
            "rows — drain skipped"
        )

    # 2) crypto history backfill — borrow only when 30-day depth is short.
    depth_floor_ts = int(time.time()) - 29 * 86400  # 30d lookback, 1d slack
    for symbol in ("BTCUSD", "ETHUSD"):
        min_ts, _max_ts = writer.bar_range(symbol, "M15")
        if min_ts is not None and min_ts <= depth_floor_ts:
            logger.info(
                "[LiveWriter] boot maintenance: %s history depth reached "
                "(M15 min_ts=%d) — backfill skipped",
                symbol, int(min_ts),
            )
            continue
        try:
            client = connection_manager.borrow_market_client(
                borrower="collector-history"
            )
            try:
                hist = backfill_symbol_history(
                    writer, client, symbol,
                    timeframes=DEFAULT_DOUBLE_CHECK_TIMEFRAMES,
                    lookback_days=30,
                )
            finally:
                connection_manager.release_market_borrow("collector-history")
            logger.info(
                "[LiveWriter] boot maintenance: history %s %s",
                symbol, json.dumps(hist, default=str),
            )
        except Exception as exc:  # noqa: BLE001 — maintenance must not kill live
            logger.error(
                "[LiveWriter] boot maintenance: %s history backfill FAILED "
                "(live acquisition continues): %s",
                symbol, exc,
            )


def _broker_bar_event_to_key_and_bar(data: dict) -> tuple[str, dict] | None:
    """Rebuild a writer bar key + BarBuilder-shaped bar from a broker bar
    event (JSON-safe: timestamps arrive ISO-encoded, period as minutes)."""
    from datetime import datetime, timezone
    minutes = data.get("period_minutes")
    if minutes is None:
        period = str(data.get("timeframe", "")).partition(":")[2] or str(data.get("timeframe", ""))
        if period.startswith("M") and period[1:].isdigit():
            minutes = int(period[1:])
    if minutes is None:
        return None
    ts_raw = data.get("time")
    if ts_raw is None:
        return None
    if isinstance(ts_raw, str):
        try:
            ts = datetime.fromisoformat(ts_raw)
        except ValueError:
            return None
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
    else:
        ts = ts_raw
    try:
        bar = {
            "time": ts,
            "open": float(data["open"]),
            "high": float(data["high"]),
            "low": float(data["low"]),
            "close": float(data["close"]),
            "volume": float(data.get("volume", 0.0)),
        }
    except (KeyError, TypeError, ValueError):
        return None
    return f"{data.get('symbol', '?').upper()}:{int(minutes)}", bar


class _BrokerTick:
    """Minimal duck-typed Tick (timestamp + bid/ask/mid) from a broker
    tick event, suitable for ``MarketHub.ingest_tick``."""

    __slots__ = ("timestamp", "bid", "ask", "mid", "symbol", "volume")

    def __init__(self, data: dict) -> None:
        from datetime import datetime, timezone
        ts = data.get("ts", data.get("timestamp"))
        if isinstance(ts, (int, float)):
            self.timestamp = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        elif isinstance(ts, str):
            self.timestamp = datetime.fromisoformat(ts)
        else:
            self.timestamp = ts  # None → hub counts it as malformed (loud)
        self.bid = data.get("bid")
        self.ask = data.get("ask")
        mid = data.get("mid")
        if mid is None:
            mid = data.get("price")
        if mid is None and self.bid is not None and self.ask is not None:
            # Card afbe0697: card-49ede470 broker ticks are mid-less
            # ({"symbol","ts","bid","ask"}) — derive mid from the quote so
            # bar production survives. When bid/ask are ALSO missing, leave
            # mid=None: the hub's malformed-tick counter rejects loud
            # (contract preserved, no silent zero-price tick).
            try:
                mid = (float(self.bid) + float(self.ask)) / 2.0
            except (TypeError, ValueError):
                mid = None
        self.mid = mid
        self.symbol = data.get("symbol")
        self.volume = data.get("volume")


def run_live_acquisition(argv: list[str] | None = None) -> int:
    """Persist live bars VIA THE BROKER feed IPC until signaled (CB2).

    This process is a BROKER FEED CLIENT (card d7776922): it never opens a
    cTrader session. Credentials custody and the single outbound connection
    belong to the connection broker (RULE #1). Broker restart → the feed
    client fails LOUD (logged CRITICAL) and auto-re-subscribes (AC-5
    recovery); a sustained outage exits transient so the supervisor
    restarts with backoff.

    Exit codes follow AME conventions: 0 clean stop (signal), 2
    human-required (config faults: invalid timeframes/symbols, an
    E_BAD_REQUEST subscription refusal — CB2 r2 rin M1 — or the attach
    stall guard, CB2 r2 rin M2), 3 transient (broker unavailable /
    sustained feed outage — supervisor restarts with backoff).
    """
    from ame_market_hub import MarketHub
    from ctrader_broker import (
        BrokerFeedClient,
        BrokerProtocolError,
        BrokerUnavailableError,
    )
    from ctrader_broker.protocol import E_BAD_REQUEST

    args = build_parser().parse_args(list(argv) if argv is not None else None)
    symbols = tuple(s.strip().upper() for s in args.symbols.split(",") if s.strip())
    try:
        timeframes = tuple(int(t) for t in args.timeframes.split(",") if t.strip())
        labels = [timeframe_label(t) for t in timeframes]
    except ValueError as exc:
        print(f"error: --timeframes invalid: {exc}", file=sys.stderr)
        return 2
    if not symbols:
        print("error: --symbols must name at least one symbol", file=sys.stderr)
        return 2

    if os.getenv("AYUMI_BOOT_MAINTENANCE", "").strip() == "1":
        # Boot maintenance borrows the engine's direct session — that path
        # is retired in CB2 (no consumer retains direct-connect). Loud skip;
        # collector re-point is CB3 scope.
        logger.warning(
            "[LiveWriter] AYUMI_BOOT_MAINTENANCE=1 ignored: gap-drain/backfill "
            "borrowed the engine's direct session, which CB2 retires "
            "(collector re-point is CB3) — maintenance skipped LOUDLY"
        )

    # Writer opens before the feed (it is the stateful part we must not
    # half-start); a writer-init failure is transient for supervisor retry.
    try:
        writer = MarketDuckDbWriter(
            args.db, max_stale_age_seconds=args.max_stale_age_seconds
        )
    except Exception as exc:
        print(
            f"error: writer init failed (db lock held or db unusable): {exc}",
            file=sys.stderr,
        )
        return 3

    hub = MarketHub()
    for symbol in symbols:
        hub.attach_symbol(symbol, timeframes)
    hub.register_bar_callback(writer.on_bar_closed)

    last_feed_event = time.time()
    disconnect_since: float | None = None
    recovered = True

    def _on_event(kind: str, data: dict) -> None:
        nonlocal last_feed_event
        last_feed_event = time.time()
        # The broker reader must never perform hub or DuckDB work. Queueing is
        # bounded and non-blocking; the writer loop preserves accepted order.
        writer.enqueue_feed_event(kind, data)

    def _on_disconnect(reason: str) -> None:
        # AC-5 fail-loud: the feed died — CRITICAL, never silent.
        nonlocal disconnect_since, recovered
        recovered = False
        disconnect_since = time.time()
        logger.critical(
            "[LiveWriter] BROKER FEED DISCONNECTED (%s) — bars stall until "
            "re-subscribe; no direct-connect fallback exists (RULE #1)",
            reason,
        )

    def _on_reconnect(result: dict) -> None:
        nonlocal recovered, disconnect_since
        recovered = True
        disconnect_since = None
        logger.warning(
            "[LiveWriter] broker feed RECOVERED (client_id=%s channels=%s) — "
            "stream re-subscribed fresh, no zombie subscriptions",
            result.get("client_id"), result.get("channels"),
        )

    client = BrokerFeedClient(
        on_event=_on_event,
        on_disconnect=_on_disconnect,
        on_reconnect=_on_reconnect,
    )
    try:
        client.subscribe(["bar", "tick"], list(symbols))
    except BrokerUnavailableError as exc:
        logger.critical("[LiveWriter] broker unavailable at start: %s", exc)
        writer.close()
        return 3
    except BrokerProtocolError as exc:
        writer.close()
        if exc.error_code == E_BAD_REQUEST:
            # CB2 r2 (rin M1): request-SHAPE refusal (unknown channel, bad
            # symbols, unsupported/unverifiable symbol attach). Restarting
            # can NEVER fix a config fault — exit human-required 2.
            logger.critical(
                "[LiveWriter] broker REFUSED subscription (E_BAD_REQUEST — "
                "config-shaped, fix the request; restart will NOT help): %s", exc,
            )
            return 2
        # E_NOT_CONNECTED / other envelope: session-state — transient,
        # supervisor restarts until the broker session is operational.
        logger.critical(
            "[LiveWriter] broker refused feed subscription (transient — "
            "supervisor restart until the broker session is operational): %s", exc,
        )
        return 3
    except Exception as exc:  # noqa: BLE001 — treat as transient
        logger.critical(
            "[LiveWriter] broker feed subscription failed (transient — "
            "supervisor restart): %s", exc,
        )
        writer.close()
        return 3

    # CB2 r2 (rin M2/L5): attach-stall reference point — the subscription
    # was ACKNOWLEDGED here; if no feed event ever arrives, that is the
    # silent-zero-bar config fault the guard below catches.
    subscribed_at = time.time()

    stop = threading.Event()

    def _handle_signal(signum, _frame) -> None:
        logger.info("[LiveWriter] signal %s — shutting down", signum)
        stop.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    #: Sustained-outage budget: disconnected longer than this exits 3.
    outage_exit_budget_s = 600.0

    logger.info(
        "[LiveWriter] live acquisition VIA BROKER started db=%s symbols=%s "
        "timeframes=%s stale_budget_s=%.0f",
        args.db, list(symbols), labels, args.max_stale_age_seconds,
    )
    exit_code = 0
    feed_tracker = FeedStateTracker()
    feed_signal: dict = {
        "feed_state": FeedStateTracker.STATE_DISCONNECTED,
        "feed_ok": False,
        "stale_symbols": {},
        "stale_s": 0.0,
    }
    try:
        while not stop.wait(args.heartbeat_seconds):
            writer.drain_feed_events(hub)
            now = time.time()
            close_ages = writer.m5_close_age(symbols)
            if not close_ages.get("_lock_timeout"):
                feed_tracker.observe(now, close_ages)
                feed_signal = feed_tracker.state(connected=recovered, now=now)
            # outage_s: wall-clock since the last ALL-FRESH observation —
            # actual bar-staleness duration, not connection state alone
            # (card 5bc7e9dd). The exit-3 DISCONNECT budget below keeps its
            # own instantaneous connection-based trigger unchanged.
            outage_s = feed_signal["stale_s"]
            logger.info(
                "[LiveWriter] bars=%d gaps=%d stale_refused=%d write_errors=%d "
                "hub=%s feed_ok=%s feed_state=%s close_age_s=%s "
                "stale_symbols=%s outage_s=%.0f",
                writer.bars_written, writer.gaps_recorded, writer.stale_refused,
                writer.write_errors,
                hub.stats().get("total_bars", 0),
                feed_signal["feed_ok"],
                feed_signal["feed_state"],
                _close_ages_log_view(close_ages),
                {s: v["close_age_s"] for s, v in feed_signal["stale_symbols"].items()},
                outage_s,
            )
            if _outage_exit_due(disconnect_since, now, outage_exit_budget_s):
                # Sustained broker outage: exit transient so the supervisor
                # restarts with backoff. Gap since last write is already
                # ledgered by continuity detection on resume.
                logger.critical(
                    "[LiveWriter] broker disconnect %.0fs > %.0fs budget — "
                    "exiting transient (3)",
                    now - disconnect_since if disconnect_since else 0.0,
                    outage_exit_budget_s,
                )
                exit_code = 3
                break
            if (
                args.feed_stall_seconds > 0
                and recovered
                and _attach_stall_expired(
                    subscribed_at, last_feed_event, args.feed_stall_seconds
                )
            ):
                # CB2 r2 (rin M2): the subscription SAYS healthy but not one
                # feed event (tick or bar) ever arrived — the configured
                # symbols are likely unsupported/unsubscribed (silent zero
                # bars). Config-shaped → exit human-required 2, never a
                # restart loop, never a silent empty stream.
                logger.critical(
                    "[LiveWriter] attach stall: subscription healthy but NO "
                    "feed event within %.0fs of subscribe — configured symbols "
                    "%s likely UNSUPPORTED/unsubscribed (card 003367a8); "
                    "exiting human-required (2)",
                    args.feed_stall_seconds, list(symbols),
                )
                exit_code = 2
                break
    finally:
        drained = 0
        for _ in range(8):
            count = writer.drain_feed_events(hub, limit=512)
            drained += count
            if count < 512:
                break
        remaining = writer._feed_events.qsize() + len(writer._overflow_gap_events)
        if remaining:
            logger.error("[LiveWriter] shutdown feed drain incomplete drained=%d remaining=%d", drained, remaining)
        client.close()
        writer.close()
        logger.info(
            "[LiveWriter] stopped exit=%d bars=%d gaps=%d",
            exit_code, writer.bars_written, writer.gaps_recorded,
        )
    return exit_code


if __name__ == "__main__":  # pragma: no cover — CLI run mode
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    sys.exit(run_live_acquisition())
