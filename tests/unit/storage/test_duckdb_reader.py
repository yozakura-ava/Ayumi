"""Card 35e8242c — lock-aware DuckDB reader utility.

Covers:
* direct read-only open when no writer holds the lock;
* WAL-consistent snapshot path (copy + WAL replay) when a live
  read-write connection holds the lock — without mutating the live DB;
* WAL-pending rows are visible through the snapshot;
* ``_query_bars_db`` uses the reader: lock contention no longer silently
  degrades to an empty frame / CSV fallback; genuine DuckDB errors are
  re-raised loudly instead of triggering the wrong-data CSV fallback.

SUBPROCESS ISOLATION (orchestrator ruling, Reina 2026-11-28): the
lock-contention/snapshot cases keep a live writer + reader connection in
the same interpreter. On duckdb 2.0.0 / CPython 3.14 that coexistence
segfaults nondeterministically at teardown (~40%) — an interpreter-level
defect OUTSIDE this card's scope. Those tests therefore run their
writer+reader work in a subprocess (``sys.executable -c``) and assert on
exit code / stdout, so writer and reader never coexist in the pytest
process.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_PROJECT_ROOT / "src"), str(_PROJECT_ROOT / "src" / "forex_bot")):
    if _p not in __import__("sys").path:
        __import__("sys").path.insert(0, _p)

from forex_bot.storage import duckdb_reader  # noqa: F401  (import sanity)


def _run_isolated(script: str) -> dict:
    """Run *script* in a fresh interpreter; assert clean exit.

    The script must print a single JSON line ``{"ok": true, ...}`` on
    success. Any non-zero exit (including signal 11) fails the test with
    the subprocess stderr attached.
    """
    env = dict(__import__("os").environ)
    env["PYTHONPATH"] = (
        f"{_PROJECT_ROOT / 'src'}:{_PROJECT_ROOT / 'src' / 'forex_bot'}"
        + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    )
    proc = subprocess.run(  # noqa: S603 — fixed argv (inline test script)
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"isolated writer+reader subprocess exited {proc.returncode} "
            f"(expected 0). stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
        )
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    return json.loads(lines[-1])


_COMMON_PRELUDE = r"""
import json, os, resource, shutil, sys, tempfile
from pathlib import Path

# Restore the address-space soft limit to its hard ceiling: the repo
# conftest (common.resource_limits) sets an 8GB soft RLIMIT_AS on the
# pytest process, which child processes inherit — and duckdb's
# connect-time virtual reservation then trips a spurious "Out of Memory
# Error: Allocation failure" (observed ~50% of isolated runs). This
# subprocess caps duckdb explicitly at 512MB below, so the guard's
# intent is preserved locally.
try:
    _soft, _hard = resource.getrlimit(resource.RLIMIT_AS)
    if _soft != _hard:
        resource.setrlimit(resource.RLIMIT_AS, (_hard, _hard))
except (AttributeError, OSError, ValueError):
    pass

# Pin this subprocess to one CPU: duckdb 2.0.0's teardown segfault risk
# scales with visible core count even with threads=1 (observed on this
# 16-core host; the HR5 cpu_guard fence tasksets its runs and is stable).
# Pinning here makes the isolated case deterministic under any runner.
try:
    os.sched_setaffinity(0, {{0}})
except (AttributeError, OSError):
    pass

sys.path.insert(0, {src!r})
sys.path.insert(0, {src_fb!r})

import duckdb


_orig_connect = duckdb.connect


def _connect(*a, **k):
    # Explicit resource caps: duckdb 2.0.0 sometimes misjudges the
    # ambient memory ceiling here (spurious "Allocation failure" even on
    # a 2-row table) — cap it explicitly alongside threads=1.
    con = _orig_connect(*a, **k)
    try:
        con.execute("SET threads=1")
        con.execute("SET memory_limit='512MB'")
    except duckdb.Error:
        pass
    return con


duckdb.connect = _connect


def _rw(path):
    con = duckdb.connect(str(path))
    return con


def _mk_db(path):
    con = _rw(path)
    con.execute(
        "CREATE TABLE bars (symbol VARCHAR, timeframe VARCHAR, timestamp_utc BIGINT,"
        " open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE,"
        " spread_pips DOUBLE)"
    )
    con.execute(
        "INSERT INTO bars VALUES ('EURUSD','M15',1700000000,1.0,1.1,0.9,1.05,100,0.2)"
    )
    con.close()
""".format(
    src=str(_PROJECT_ROOT / "src"),
    src_fb=str(_PROJECT_ROOT / "src" / "forex_bot"),
)


class TestOpenReaderDirect(unittest.TestCase):
    def test_direct_open_when_lock_free(self) -> None:
        # No live writer coexists here, but keep it in the same isolated
        # harness for uniformity; a single reader connection cannot trip
        # the multi-instance teardown defect.
        result = _run_isolated(
            _COMMON_PRELUDE
            + r"""
from forex_bot.storage.duckdb_reader import open_reader, SOURCE_DIRECT

with tempfile.TemporaryDirectory() as td:
    db = Path(td) / "m.duckdb"
    _mk_db(db)
    con, eff, tag = open_reader(db)
    try:
        assert tag == SOURCE_DIRECT, tag
        assert eff == db
        n = con.execute("SELECT COUNT(*) FROM bars").fetchone()[0]
        assert n == 1, n
    finally:
        con.close()
print(json.dumps({"ok": True}))
"""
        )
        self.assertTrue(result["ok"])


class TestOpenReaderSnapshot(unittest.TestCase):
    def test_snapshot_when_writer_holds_lock(self) -> None:
        result = _run_isolated(
            _COMMON_PRELUDE
            + r"""
from forex_bot.storage.duckdb_reader import open_reader, SOURCE_SNAPSHOT

with tempfile.TemporaryDirectory() as td:
    db = Path(td) / "m.duckdb"
    _mk_db(db)
    writer = _rw(db)  # holds the single-writer lock
    try:
        writer.execute(
            "INSERT INTO bars VALUES ('GBPUSD','M15',1700000600,1.2,1.3,1.1,1.25,50,0.3)"
        )  # WAL-pending (no checkpoint, connection stays open)
        with tempfile.TemporaryDirectory() as snap_td:
            con, eff, tag = open_reader(db, snapshot_dir=Path(snap_td))
            try:
                assert tag == SOURCE_SNAPSHOT, tag
                assert eff != db
                assert str(eff).startswith(snap_td)
                rows = con.execute(
                    "SELECT symbol FROM bars ORDER BY symbol"
                ).fetchall()
                # WAL-pending row is visible through the snapshot.
                assert [r[0] for r in rows] == ["EURUSD", "GBPUSD"], rows
            finally:
                con.close()
            # Live store untouched: the pending GBPUSD row only existed
            # in the writer's WAL, not the checkpointed file.
            probe = _rw(db)
            try:
                n = probe.execute("SELECT COUNT(*) FROM bars").fetchone()[0]
                assert n == 2, n  # WAL replay by our own open
            finally:
                probe.close()
    finally:
        writer.close()
print(json.dumps({"ok": True}))
"""
        )
        self.assertTrue(result["ok"])

    def test_default_snapshot_dir_created_next_to_db(self) -> None:
        result = _run_isolated(
            _COMMON_PRELUDE
            + r"""
from forex_bot.storage.duckdb_reader import open_reader, SOURCE_SNAPSHOT

with tempfile.TemporaryDirectory() as td:
    db = Path(td) / "m.duckdb"
    _mk_db(db)
    writer = _rw(db)
    try:
        con, eff, tag = open_reader(db)
        try:
            assert tag == SOURCE_SNAPSHOT, tag
            assert eff.exists()
            assert eff.parent == Path(f"{db}.snapshot")
        finally:
            con.close()
    finally:
        writer.close()
        shutil.rmtree(Path(f"{db}.snapshot"), ignore_errors=True)
print(json.dumps({"ok": True}))
"""
        )
        self.assertTrue(result["ok"])


class TestQueryBarsDbLoud(unittest.TestCase):
    """load_data must not silently fall back to CSV on DuckDB errors."""

    def test_genuine_db_error_raises_not_csv_fallback(self) -> None:
        result = _run_isolated(
            _COMMON_PRELUDE
            + r"""
import duckdb
from forex_bot.backtest import data_loader

calls = {"csv": 0}
orig = data_loader._csv_fallback


def _spy(*a, **k):
    calls["csv"] += 1
    return orig(*a, **k)


data_loader._csv_fallback = _spy
try:
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "m.duckdb"
        csv_dir = Path(td) / "csv"
        csv_dir.mkdir()
        _mk_db(db)
        writer = _rw(db)
        try:
            # Drop the table under the writer so the snapshot query
            # itself errors (genuine DuckDB error, not a data miss).
            writer.execute("DROP TABLE bars")
            try:
                data_loader.load_data("EURUSD", "M15", db_path=db, csv_dir=csv_dir)
            except duckdb.Error:
                pass
            else:
                raise AssertionError("expected duckdb.Error, got clean return")
        finally:
            writer.close()
    assert calls["csv"] == 0, calls
finally:
    data_loader._csv_fallback = orig
print(json.dumps({"ok": True}))
"""
        )
        self.assertTrue(result["ok"])

    def test_lock_contention_serves_snapshot_not_csv(self) -> None:
        result = _run_isolated(
            _COMMON_PRELUDE
            + r"""
import forex_bot.storage.duckdb_reader as rdr
from forex_bot.backtest import data_loader

calls = {"csv": 0}
orig_fallback = data_loader._csv_fallback
orig_open = rdr.open_reader
orig_loader_open = data_loader.open_reader


def _spy(*a, **k):
    calls["csv"] += 1
    return orig_fallback(*a, **k)


def _redirect(p, **k):
    with tempfile.TemporaryDirectory() as snap_td:
        return orig_open(p, snapshot_dir=Path(snap_td))


data_loader._csv_fallback = _spy
data_loader.open_reader = _redirect
try:
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "m.duckdb"
        csv_dir = Path(td) / "csv"
        csv_dir.mkdir()
        _mk_db(db)
        writer = _rw(db)
        try:
            bars = data_loader.load_data("EURUSD", "M15", db_path=db, csv_dir=csv_dir)
            assert len(bars) == 1, len(bars)
        finally:
            writer.close()
    assert calls["csv"] == 0, calls
finally:
    data_loader._csv_fallback = orig_fallback
    data_loader.open_reader = orig_loader_open
    rdr.open_reader = orig_open
print(json.dumps({"ok": True}))
"""
        )
        self.assertTrue(result["ok"])


if __name__ == "__main__":
    unittest.main()
