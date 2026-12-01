"""Targeted tests for scripts/backup_duckdb_nightly.py (card db43689f).

HR5 scope: this file only. Everything runs against synthetic DuckDB files
in tmp_path — the live engine DB is never opened by these tests.
"""

from __future__ import annotations

import importlib.util
import os
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backup_duckdb_nightly.py"
_spec = importlib.util.spec_from_file_location("backup_duckdb_nightly", _SCRIPT)
backup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backup)
BackupError = backup.BackupError


def test_production_constants_have_no_placeholder_paths():
    """Card 6de132d8: constants must be REAL paths — no '<user>' placeholders.

    origin/main carried sanitized placeholders, making the nightly job fail
    with a misleading 'live database is missing' error.
    """
    for name, val in (("PYTHON", backup.PYTHON), ("LIVE_DB", str(backup.LIVE_DB)),
                      ("LIVE_WAL", str(backup.LIVE_WAL)),
                      ("BACKUP_DIR", str(backup.BACKUP_DIR)),
                      ("OPS_DIR", str(backup.OPS_DIR))):
        assert "<user>" not in val, f"{name} still carries a placeholder: {val}"
    assert backup.PYTHON.startswith("/home/ava-agent/projects/Ayumi/")
    assert str(backup.LIVE_DB).startswith("/home/ava-agent/projects/Ayumi/")


def test_placeholder_guard_raises_actionable_error():
    """Card 6de132d8: the guard must fail loud with the actionable message,
    not a generic missing-file error, on a sanitized checkout."""
    # On real-path constants the guard passes silently; simulate the sanitized
    # deploy by monkeypatching a constant to the placeholder form.
    import types
    real = backup.PYTHON
    backup.PYTHON = "/home/<user>/projects/Ayumi/.venv/bin/python"
    try:
        with pytest.raises(BackupError) as excinfo2:
            backup.assert_no_placeholder_paths()
        assert "placeholder-paths detected" in str(excinfo2.value)
        assert "6de132d8" in str(excinfo2.value)
    finally:
        backup.PYTHON = real
    assert "<user>" not in str(backup.PYTHON)
    # and the passing path raises nothing
    backup.assert_no_placeholder_paths()


def _make_bars_db(db_path: Path, n_rows: int = 5) -> duckdb.DuckDBPyConnection:
    """Create a tiny `bars` db; leave the connection OPEN so a WAL exists,
    mimicking the live engine's active-WAL state."""
    con = duckdb.connect(str(db_path))
    con.execute(
        "CREATE TABLE bars (symbol VARCHAR, timeframe VARCHAR, timestamp_utc TIMESTAMP)"
    )
    for i in range(n_rows):
        con.execute(
            "INSERT INTO bars VALUES ('XAUUSD', 'H1', TIMESTAMP '2026-11-15 10:00:00'"
            f" + INTERVAL {i} HOUR)"
        )
    return con  # caller decides when to close (WAL present while open)


def test_production_constants_are_absolute_and_pinned():
    """HR50/cron safety: absolute paths, explicit interpreter, keep-daily 14."""
    assert os.path.isabs(str(backup.LIVE_DB))
    assert os.path.isabs(str(backup.BACKUP_DIR))
    assert os.path.isabs(str(backup.OPS_DIR))
    assert backup.PYTHON == "/home/ava-agent/projects/Ayumi/.venv/bin/python"
    assert backup.KEEP_DAILY == 14
    assert str(backup.LIVE_WAL) == str(backup.LIVE_DB) + ".wal"


def test_snapshot_with_active_wal_then_checkpoint_replay(tmp_path):
    """Method (b) proof: copy db+wal while a writer holds the db open, then
    checkpoint-replay recovers every committed row into the artifact."""
    live = tmp_path / "ayumi_market.duckdb"
    con = _make_bars_db(live, n_rows=7)  # WAL active; connection still open
    try:
        assert Path(str(live) + ".wal").exists(), "expected an active WAL"
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        backup.snapshot_files(live, Path(str(live) + ".wal"), scratch)
        bars = backup.checkpoint_replay(scratch / live.name)
        assert bars == 7
    finally:
        con.close()
    # the live file was never written by the backup path
    con2 = duckdb.connect(str(live), read_only=True)
    try:
        assert con2.execute("SELECT COUNT(*) FROM bars").fetchone()[0] == 7
    finally:
        con2.close()


def test_guard_rejects_missing_zero_and_truncated(tmp_path):
    good = tmp_path / "good.duckdb"
    good.write_bytes(b"x" * 4096)
    assert backup.run_guard(good, min_bytes=1024)["bytes"] == 4096

    with pytest.raises(BackupError, match="missing"):
        backup.run_guard(tmp_path / "nope.duckdb", min_bytes=1024)

    zero = tmp_path / "zero.duckdb"
    zero.write_bytes(b"")
    with pytest.raises(BackupError, match="zero-byte"):
        backup.run_guard(zero, min_bytes=1024)

    trunc = tmp_path / "trunc.duckdb"
    trunc.write_bytes(b"x" * 512)
    with pytest.raises(BackupError, match="undersized"):
        backup.run_guard(trunc, min_bytes=1024)

    with pytest.raises(BackupError, match="missing"):
        backup.min_bytes_for(tmp_path / "absent-live.duckdb")


def test_full_run_success_resets_counter(tmp_path):
    live = tmp_path / "ayumi_market.duckdb"
    con = _make_bars_db(live, n_rows=3)
    bdir = tmp_path / "backups"
    odir = tmp_path / "ops"
    try:
        artifact = backup.run_backup(live_db=live, live_wal=Path(str(live) + ".wal"),
                                     backup_dir=bdir, ops_dir=odir, min_bytes=1)
    finally:
        con.close()
    assert artifact.exists()
    assert backup.ARTIFACT_RE.match(artifact.name)
    assert backup.read_counter(bdir) == 0
    assert not any(odir.glob("ALERT-*"))


def test_two_consecutive_failures_alert_into_ops(tmp_path):
    """Checklist edge case 5: counter persisted next to artifacts; 2nd
    consecutive failure writes data/ops/ ALERT and fails loud."""
    live = tmp_path / "ayumi_market.duckdb"
    con = _make_bars_db(live, n_rows=3)
    bdir = tmp_path / "backups"
    odir = tmp_path / "ops"
    try:
        # floor absurdly high -> every attempt fails the size guard
        with pytest.raises(BackupError):
            backup.run_backup(live_db=live, live_wal=Path(str(live) + ".wal"),
                              backup_dir=bdir, ops_dir=odir, min_bytes=1 << 30)
        assert backup.read_counter(bdir) == 1
        assert not any(odir.glob("ALERT-*")), "no alert after the 1st failure"

        with pytest.raises(BackupError):
            backup.run_backup(live_db=live, live_wal=Path(str(live) + ".wal"),
                              backup_dir=bdir, ops_dir=odir, min_bytes=1 << 30)
        assert backup.read_counter(bdir) == 2
        alerts = list(odir.glob("ALERT-duckdb-nightly-backup-*.md"))
        assert len(alerts) == 1, "2nd consecutive failure must write exactly one alert"
        assert "consecutive_failures: 2" in alerts[0].read_text()
    finally:
        con.close()


def test_verify_artifact_counters_and_guard(tmp_path):
    live = tmp_path / "ayumi_market.duckdb"
    live.write_bytes(b"x" * (2 * 1024 * 1024))
    bdir = tmp_path / "backups"
    odir = tmp_path / "ops"

    bad = tmp_path / "bad.duckdb"
    bad.write_bytes(b"x" * 64)
    with pytest.raises(BackupError):
        backup.verify_artifact(bad, backup_dir=bdir, ops_dir=odir,
                               live_db=live, min_bytes=1024)
    assert backup.read_counter(bdir) == 1
    with pytest.raises(BackupError):
        backup.verify_artifact(bad, backup_dir=bdir, ops_dir=odir,
                               live_db=live, min_bytes=1024)
    assert backup.read_counter(bdir) == 2
    assert len(list(odir.glob("ALERT-*.md"))) == 1

    ok = tmp_path / "ok.duckdb"
    ok.write_bytes(b"x" * 2048)
    info = backup.verify_artifact(ok, backup_dir=bdir, ops_dir=odir,
                                  live_db=live, min_bytes=1024)
    assert info["bytes"] == 2048
    assert backup.read_counter(bdir) == 0, "success resets the counter"


def test_prune_keep_daily_14(tmp_path):
    def name(y, m, d, hh, mm, ss):
        return f"ayumi_market-{y:04d}{m:02d}{d:02d}-{hh:02d}{mm:02d}{ss:02d}.duckdb"

    paths = []
    # 16 distinct days back-to-back ending 2026-11-15, plus a same-day
    # duplicate (only the newest of the day survives) and two old days.
    days = [(2026, 10, d) for d in range(31, 14, -1)]  # Oct 31..Oct 15 (17 days)
    for i, (y, m, d) in enumerate(days):
        p = tmp_path / name(y, m, d, 5, 17, 0)
        p.write_bytes(b"db")
        paths.append(p)
    dup = tmp_path / name(2026, 10, 31, 9, 0, 0)  # newer same-day duplicate
    dup.write_bytes(b"db")
    old = tmp_path / name(2026, 9, 1, 5, 17, 0)
    old.write_bytes(b"db")
    stray = tmp_path / "unrelated.txt"
    stray.write_bytes(b"keep me")

    result = backup.prune_backups(tmp_path, keep_daily=14)

    # 14 most recent distinct days survive; Oct-15 and Sep-1 days pruned.
    survivors = {p.name for p in tmp_path.iterdir() if p.is_file()}
    assert stray.name in survivors, "non-artifact files are never pruned"
    assert (tmp_path / name(2026, 10, 31, 9, 0, 0)).exists(), "newest of the day kept"
    assert not (tmp_path / name(2026, 10, 31, 5, 17, 0)).exists(), "older dup pruned"
    assert not (tmp_path / name(2026, 9, 1, 5, 17, 0)).exists()
    assert result["kept"] == 14 and len(result["deleted"]) == 5
    for y, m, d in days[-3:]:  # the 3 oldest of the 17 days (Oct 15/16/17)
        assert not (tmp_path / name(y, m, d, 5, 17, 0)).exists()
    assert (tmp_path / name(2026, 10, 18, 5, 17, 0)).exists()
