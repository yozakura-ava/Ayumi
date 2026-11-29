"""Lock-aware DuckDB reader utility (card 35e8242c).

DuckDB allows a single process to hold the file lock. While the live
writer (``market_duckdb_writer``) runs, a plain
``duckdb.connect(read_only=True)`` against the live store fails with
``IO Error: Could not set lock`` — and historically each benchmark /
factory job worked around that with its own ad-hoc file copy, or worse,
silently fell back to a recency-only CSV (wrong-data trap, benchmark
report 552335cc §0.1 row 3).

This module is the ONE shared reader path:

* Try a direct ``read_only`` open first (works whenever the writer is
  not contending).
* On lock contention, pin a snapshot: copy the DB file plus its WAL to
  a caller-owned directory and open the copy ``read_only`` — duckdb
  replays the WAL on the read-only open (verified on duckdb 2.0.0),
  giving a WAL-consistent read without touching the live store.
* Surface ``source_tag`` (``"direct"`` / ``"snapshot"``) so callers can
  log which path served the read.

Semantics intentionally match the pattern previously inlined in
``scripts/check_bar_freshness.py`` (now delegating here) and
``src/forex_bot/adapters/ctrader/warmup_seed.py``.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import duckdb

logger = logging.getLogger(__name__)

SOURCE_DIRECT = "direct"
SOURCE_SNAPSHOT = "snapshot"


def open_reader(
    db_path: str | Path,
    *,
    snapshot_dir: str | Path | None = None,
) -> tuple[duckdb.DuckDBPyConnection, Path, str]:
    """Open a read connection to ``db_path``, tolerating a live writer.

    Returns ``(connection, effective_db_path, source_tag)``:

    * ``source_tag == "direct"`` — the live DB opened ``read_only``.
    * ``source_tag == "snapshot"`` — a WAL-consistent pinned copy under
      ``snapshot_dir`` (default ``<db_path>.snapshot``) served the read
      because the writer held the lock.

    The caller owns closing the connection. The snapshot copy (when
    made) is NOT removed here: callers that need cleanup should pass an
    explicit ``snapshot_dir`` (e.g. a ``TemporaryDirectory``) and remove
    it themselves, so a snapshot is never silently recycled under a
    still-open connection.
    """
    db_path = Path(db_path)

    def _tune(con: duckdb.DuckDBPyConnection) -> duckdb.DuckDBPyConnection:
        # Readers run single-threaded (factory spec 6.2 caps): avoids the
        # multi-core TaskScheduler teardown segfault seen with bare connects
        # in short-lived pytest processes, and matches benchmark caps.
        try:
            con.execute("SET threads=1")
        except duckdb.Error:
            pass
        return con

    try:
        return _tune(duckdb.connect(str(db_path), read_only=True)), db_path, SOURCE_DIRECT
    except duckdb.Error:
        logger.info(
            "open_reader: direct read-only open of %s failed (writer lock/IO); pinning snapshot",
            db_path,
        )
    snap_root = Path(snapshot_dir) if snapshot_dir is not None else Path(f"{db_path}.snapshot")
    snap_root.mkdir(parents=True, exist_ok=True)
    snap_db = snap_root / db_path.name
    shutil.copy2(db_path, snap_db)
    wal = db_path.with_name(db_path.name + ".wal")
    if wal.exists():
        # Copy the WAL alongside the DB so opening the copy replays the
        # pending writes (verified on duckdb 2.0.0, read_only=True —
        # same mechanism as warmup_seed copy-then-read). We deliberately
        # do NOT open the copy read-write to CHECKPOINT it: a read-write
        # replay/checkpoint open of the copy segfaults nondeterministically
        # when the live writer connection shares this process, while the
        # read-only open replays the WAL crash-free.
        shutil.copy2(wal, snap_root / wal.name)
    return _tune(duckdb.connect(str(snap_db), read_only=True)), snap_db, SOURCE_SNAPSHOT
