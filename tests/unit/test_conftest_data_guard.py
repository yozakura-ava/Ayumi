"""Guard WAL-awareness proof (card 46d7cfed, 2026-11-27).

The repo-level ``_guard_repo_data_writes`` autouse fixture must NOT attribute
the LIVE ayumi-engine writer's DuckDB store/WAL writes
(``data/ayumi_market.duckdb`` / ``.wal``) to a pytest test running in the
main checkout. These tests drive the real fixture code against a throwaway
``data/`` tree (repo root monkeypatched to ``tmp_path``) — the live
``data/ayumi_market.duckdb`` is never opened or touched here.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

# Load tests/conftest.py by explicit path (importing the name "conftest"
# normally is ambiguous under pytest's own conftest machinery).
_CONFTEST_PATH = Path(__file__).resolve().parents[1] / "conftest.py"
_spec = importlib.util.spec_from_file_location("_repo_tests_conftest", _CONFTEST_PATH)
conftest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(conftest)


def _run_guard(repo_root: Path, monkeypatch, engine_running: bool, mutate):
    """Drive the real _guard_repo_data_writes fixture body around ``mutate``.

    Returns the list of violation messages (empty list = guard stayed silent).
    """
    data_dir = repo_root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(conftest, "_REPO_ROOT", repo_root)
    monkeypatch.setattr(conftest, "_is_engine_running", lambda: engine_running)
    fixture_gen = conftest._guard_repo_data_writes.__wrapped__()
    next(fixture_gen)  # snapshot taken, "test body" starts
    mutate(data_dir)
    try:
        next(fixture_gen)  # teardown comparison; StopIteration = no violations
        return []
    except StopIteration:
        return []
    except pytest.fail.Exception as exc:  # pytest.fail(...) raises Failed
        return [str(exc)]


def _touch(path: Path) -> None:
    path.write_bytes(path.read_bytes() + b"x") if path.exists() else path.write_bytes(b"x")


def _make_live_store(data_dir: Path) -> tuple[Path, Path]:
    data_dir.mkdir(parents=True, exist_ok=True)
    db = data_dir / "ayumi_market.duckdb"
    wal = data_dir / "ayumi_market.duckdb.wal"
    db.write_bytes(b"DUCKDB-FIXTURE")
    wal.write_bytes(b"WAL-FIXTURE")
    return db, wal


def test_wal_mutation_not_attributed_when_engine_running(tmp_path, monkeypatch):
    """Regression (card 46d7cfed): a live writer's db/.wal mutation during a
    test must not trip the guard while the engine is running."""
    db, wal = _make_live_store(tmp_path / "data")

    violations = _run_guard(
        tmp_path, monkeypatch, engine_running=True, mutate=lambda d: _touch(wal)
    )
    assert violations == [], f"WAL mutation falsely attributed to the test: {violations}"

    violations = _run_guard(
        tmp_path, monkeypatch, engine_running=True, mutate=lambda d: _touch(db)
    )
    assert violations == [], f"live-store mutation falsely attributed: {violations}"


def test_wal_mutation_still_flagged_when_engine_down(tmp_path, monkeypatch):
    """Conditional-exemption contract preserved: with no live engine, a write
    to the duckdb store/WAL is still a hard violation (genuine test pollution)."""
    db, wal = _make_live_store(tmp_path / "data")

    violations = _run_guard(
        tmp_path, monkeypatch, engine_running=False, mutate=lambda d: _touch(wal)
    )
    assert violations and "ayumi_market.duckdb.wal" in violations[0]


def test_other_data_writes_still_flagged_when_engine_running(tmp_path, monkeypatch):
    """The exemption is per-basename: a test writing any OTHER data/ file is
    still flagged even with the engine running."""
    _make_live_store(tmp_path / "data")

    violations = _run_guard(
        tmp_path,
        monkeypatch,
        engine_running=True,
        mutate=lambda d: (d / "unrelated_state.json").write_text("{}"),
    )
    assert violations and "unrelated_state.json" in violations[0]


def test_exempt_names_cover_live_store_files():
    """The exemption set names the live store + WAL (basename match)."""
    assert "ayumi_market.duckdb" in conftest._EXTERNAL_WRITER_FILES
    assert "ayumi_market.duckdb.wal" in conftest._EXTERNAL_WRITER_FILES


def test_cb3_collector_signature_engages_exemption(tmp_path, monkeypatch):
    """Regression (card ce0ca25f): the LIVE CB3 collector daemon's DuckDB
    store/WAL mutation must not trip the guard while the collector is
    running — its cmdline signature engages the same conditional exemption
    as the forward-test engine. (T0: card 455dac59, 2026-11-26 14:46Z.)"""
    db, wal = _make_live_store(tmp_path / "data")

    violations = _run_guard(
        tmp_path, monkeypatch, engine_running=True, mutate=lambda d: _touch(wal)
    )
    assert violations == [], f"collector WAL mutation falsely attributed: {violations}"
    violations = _run_guard(
        tmp_path, monkeypatch, engine_running=True, mutate=lambda d: _touch(db)
    )
    assert violations == [], f"collector store mutation falsely attributed: {violations}"


def test_engine_signatures_include_cb3_collector():
    """The /proc detection set names the CB3 collector launch surface
    (``scripts/cb3_collector.py``), not just the forward-test engine."""
    assert "cb3_collector" in conftest._ENGINE_CMDLINE_SIGNATURES


def test_collector_writes_still_flagged_when_collector_down(tmp_path, monkeypatch):
    """No weakening (AC3): with no live collector/engine process, a test's
    write to the store/WAL/lock is still a hard guard violation."""
    data_dir = tmp_path / "data"
    db, wal = _make_live_store(data_dir)
    lock = data_dir / "ayumi_market.lock"
    lock.write_bytes(b"LOCK-FIXTURE")
    for path in (wal, db, lock):
        violations = _run_guard(
            tmp_path, monkeypatch, engine_running=False,
            mutate=lambda d, p=path: _touch(p),
        )
        assert violations, f"write to {path.name} NOT flagged with writer down"


def test_lock_sidecar_exempt_when_writer_running(tmp_path, monkeypatch):
    """The single-writer flock sidecar (data/ayumi_market.lock) is exempt
    while a live writer runs; unrelated files still fail (per-basename)."""
    data_dir = tmp_path / "data"
    _make_live_store(data_dir)
    lock = data_dir / "ayumi_market.lock"
    lock.write_bytes(b"LOCK-FIXTURE")
    violations = _run_guard(
        tmp_path, monkeypatch, engine_running=True, mutate=lambda d: _touch(lock)
    )
    assert violations == [], f"lock churn falsely attributed: {violations}"
