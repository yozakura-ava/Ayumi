"""Targeted tests — standalone capture-continuity checker (card 68d3ecee; AC5).

Covers: clean store exits 0 with no alarm; planted gap exits nonzero with
the missing id in machine-readable output; multi-gap and multi-group
scans; edits/tombstones do not create false gaps; error path exit 1.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import duckdb
import pytest

import intel_capture.continuity_checker as continuity_checker
from intel_capture.capture_store import CapturedMessage, RawCaptureStore
from intel_capture.continuity_checker import (
    ATTACH_ATTEMPTS,
    ATTACH_BACKOFF_SECONDS,
    EXIT_ALARM,
    EXIT_CLEAN,
    EXIT_ERROR,
    LockContentionError,
    check_store,
    main,
    scan_gaps,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def fill(store: RawCaptureStore, group_id: str, message_ids) -> None:
    for mid in message_ids:
        store.insert_message(
            CapturedMessage(
                platform="telegram",
                group_id=group_id,
                message_id=mid,
                raw_text=f"m{mid}",
            )
        )


def test_scan_gaps_unit():
    assert scan_gaps([]) == []
    assert scan_gaps([42]) == []
    assert scan_gaps([1, 2, 3]) == []
    assert scan_gaps([1, 2, 4, 5]) == [3]
    assert scan_gaps([5, 1, 4, 9, 7]) == [2, 3, 6, 8]  # unordered, multi-gap
    assert scan_gaps([7, 8, 9, 11]) == [10]


def test_clean_store_exits_zero_silent(tmp_path, capsys):
    db = tmp_path / "raw_capture.duckdb"
    s = RawCaptureStore(db)
    fill(s, "g1", range(1, 11))
    s.close()

    rc = main(["--db", str(db)])
    out = json.loads(capsys.readouterr().out)
    assert rc == EXIT_CLEAN == 0
    assert out["status"] == "clean"
    assert out["gap_count"] == 0
    assert out["groups"][0]["message_count"] == 10
    assert out["groups"][0]["gaps"] == []


def test_planted_gap_alarms_nonzero_machine_readable(tmp_path, capsys):
    db = tmp_path / "raw_capture.duckdb"
    s = RawCaptureStore(db)
    fill(s, "g1", [1, 2, 3, 4, 5, 7, 8, 9, 10])  # 6 planted-missing
    s.close()

    rc = main(["--db", str(db)])
    out = json.loads(capsys.readouterr().out)
    assert rc == EXIT_ALARM
    assert rc != 0
    assert out["status"] == "gaps"
    assert out["gap_count"] == 1
    assert out["groups"][0]["gaps"] == [6]
    assert out["groups"][0]["message_count"] == 9


def test_multiple_groups_reported_separately(tmp_path):
    db = tmp_path / "raw_capture.duckdb"
    s = RawCaptureStore(db)
    fill(s, "g-clean", [1, 2, 3, 4, 5])
    fill(s, "g-gapped", [1, 2, 4])  # 3 missing
    s.close()  # checker attaches read-only in its own connection

    report = check_store(db)
    by_group = {g["group_id"]: g for g in report["groups"]}
    assert by_group["g-clean"]["gaps"] == []
    assert by_group["g-gapped"]["gaps"] == [3]
    assert report["status"] == "gaps"
    assert report["gap_count"] == 1


def test_edits_and_tombstones_do_not_create_false_gaps(tmp_path):
    db = tmp_path / "raw_capture.duckdb"
    s = RawCaptureStore(db)
    fill(s, "g1", [1, 2, 3, 4, 5])
    s.apply_edit("telegram", "g1", 3, raw_text="edited")
    s.record_delete("telegram", "g1", 4)
    s.close()  # checker attaches read-only in its own connection

    report = check_store(db)
    assert report["status"] == "clean"
    assert report["gap_count"] == 0
    rc = main(["--db", str(db)])
    assert rc == EXIT_CLEAN


def test_error_path_missing_db_exits_one(tmp_path, capsys):
    rc = main(["--db", str(tmp_path / "absent.duckdb")])
    out = json.loads(capsys.readouterr().out)
    assert rc == EXIT_ERROR
    assert rc != 0
    assert out["status"] == "error"
    assert "error" in out


def test_checker_reads_metadata_only(tmp_path):
    """Privacy: the checker's output carries ids/counts only — no content,
    no poster identities (grep the full report for planted content)."""
    db = tmp_path / "raw_capture.duckdb"
    s = RawCaptureStore(db)
    fill(s, "g1", [1, 2])
    s.insert_message(
        CapturedMessage(
            platform="telegram", group_id="g1", message_id=3,
            raw_text="SECRET-CONTENT-MARKER",
            poster_name="SECRET-POSTER-MARKER",
        )
    )
    s.close()  # checker attaches read-only in its own connection

    report = check_store(db)
    blob = json.dumps(report)
    assert "SECRET-CONTENT-MARKER" not in blob
    assert "SECRET-POSTER-MARKER" not in blob


def _checker_env() -> dict[str, str]:
    """Subprocess env exposing the worktree's src/ (service-unit parity)."""
    env = os.environ.copy()
    src = str(REPO_ROOT / "src")
    if env.get("PYTHONPATH"):
        env["PYTHONPATH"] = f"{src}{os.pathsep}{env['PYTHONPATH']}"
    else:
        env["PYTHONPATH"] = src
    return env


def test_attach_retries_through_transient_lock_conflict(tmp_path, monkeypatch):
    """Bounded retry rides out a writer session that closes mid-tick."""
    db = tmp_path / "raw_capture.duckdb"
    s = RawCaptureStore(db)
    fill(s, "g1", [1, 2, 3])
    s.close()

    real_connect = duckdb.connect
    attempts = {"n": 0}

    def flaky_connect(path, read_only=False, **kwargs):
        attempts["n"] += 1
        if attempts["n"] <= ATTACH_ATTEMPTS - 1:
            raise duckdb.IOException(
                "IO Error: Could not set lock on file: Conflicting lock is held"
            )
        return real_connect(path, read_only=read_only, **kwargs)

    monkeypatch.setattr(duckdb, "connect", flaky_connect)
    monkeypatch.setattr(continuity_checker.time, "sleep", lambda _s: None)
    report = check_store(db)
    assert attempts["n"] == ATTACH_ATTEMPTS
    assert report["status"] == "clean"


def test_persistent_lock_conflict_raises_lock_contention_error(tmp_path, monkeypatch):
    """Final lock-contention failure surfaces as the distinct error class."""

    def always_locked(path, read_only=False, **kwargs):
        raise duckdb.IOException(
            "IO Error: Could not set lock on file: Conflicting lock is held"
        )

    monkeypatch.setattr(duckdb, "connect", always_locked)
    monkeypatch.setattr(continuity_checker.time, "sleep", lambda _s: None)
    with pytest.raises(LockContentionError):
        check_store(tmp_path / "busy.duckdb")


def test_concurrent_writer_session_lock_contention_then_clean_after_close(tmp_path):
    """Cross-process concurrent attach (rin r1 M1, live-probed semantics).

    DuckDB holds an exclusive file lock for the writer connection's whole
    lifetime: with a capture-writer session held OPEN, a checker tick
    retries briefly, then exits 1 with JSON reason=lock_contention; after
    the writer closes, the next tick is clean (exit 0)."""
    db = tmp_path / "raw_capture.duckdb"
    store = RawCaptureStore(db)  # writer session deliberately held OPEN
    fill(store, "g1", [1, 2, 3])

    cmd = [sys.executable, "-m", "intel_capture.continuity_checker", "--db", str(db)]
    env = _checker_env()

    started = time.monotonic()
    blocked = subprocess.run(
        cmd, capture_output=True, text=True, timeout=30, env=env, cwd=REPO_ROOT
    )
    elapsed = time.monotonic() - started

    assert blocked.returncode == EXIT_ERROR == 1
    out = json.loads(blocked.stdout)
    assert out["status"] == "error"
    assert out["reason"] == "lock_contention"
    # Both bounded-retry backoff sleeps must have elapsed (2 x 0.5 s).
    assert elapsed >= 0.9 * (ATTACH_ATTEMPTS - 1) * ATTACH_BACKOFF_SECONDS

    store.close()  # writer session ends -> exclusive file lock released
    clean = subprocess.run(
        cmd, capture_output=True, text=True, timeout=30, env=env, cwd=REPO_ROOT
    )
    assert clean.returncode == EXIT_CLEAN == 0
    clean_out = json.loads(clean.stdout)
    assert clean_out["status"] == "clean"
    assert clean_out["gap_count"] == 0