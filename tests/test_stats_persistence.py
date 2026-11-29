"""Targeted tests for the stats persistence writer (card ad7f1c7e, HR5 targeted).

Covers: happy path, idempotent re-run (no duplicate rows), fail-loud paths.
Uses the real TimescaleDB (migration 006) with a unique per-test ``source`` tag
and cleans up its own rows; no fixtures are touched.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import psycopg2

from tournament.stats_persistence import CREDSTORE_PATH
import pytest

from tournament.stats_persistence import (
    StatsPersistenceError,
    content_hash,
    persist_scorecard,
    resolve_connection_string,
)


def _payload(strategy_id: str = "test_strategy") -> dict:
    return {
        "columns": ["strategy_id", "symbol", "timeframe", "return_pct"],
        "meta": {
            "harness_meta": {
                "symbol": "XAUUSD",
                "timeframe": "H1",
                "start_date": "2024-01-01",
                "end_date": "2024-03-01",
            }
        },
        "rows": [
            {
                "strategy_id": strategy_id,
                "symbol": "XAUUSD",
                "timeframe": "H1",
                "return_pct": 1.23,
            }
        ],
    }


@pytest.fixture()
def db_conn():
    # Re-enable real persistence: conftest disables it suite-wide by default.
    monkeypatch_off()
    conn = psycopg2.connect(resolve_connection_string())
    yield conn
    conn.close()
    os.environ.pop("AYUMI_DISABLE_DB_PERSIST", None)


def monkeypatch_off() -> None:
    os.environ.pop("AYUMI_DISABLE_DB_PERSIST", None)


@pytest.fixture()
def source_tag():
    """Unique source per test + guaranteed row cleanup.  Re-enables real
    persistence (conftest disables it suite-wide by default)."""
    os.environ.pop("AYUMI_DISABLE_DB_PERSIST", None)
    tag = f"test:stats_persistence:{uuid.uuid4().hex[:12]}"
    yield tag
    # Cleanup uses the credstore URL directly: a test may have poisoned
    # $AYUMI_DATABASE_URL with a bad password (connect-failure test).
    conn = psycopg2.connect(CREDSTORE_PATH.read_text(encoding="utf-8").strip())
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM scorecard_runs WHERE source = %s", (tag,))
        conn.commit()
    finally:
        conn.close()


def _count(conn, source: str) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM scorecard_runs WHERE source = %s", (source,))
        return cur.fetchone()[0]


def test_persist_happy_path(db_conn, source_tag):
    inserted = persist_scorecard(_payload(), source_tag)
    assert inserted == 1
    assert _count(db_conn, source_tag) == 1


def test_persist_idempotent_rerun_no_duplicates(db_conn, source_tag):
    payload = _payload()
    assert persist_scorecard(payload, source_tag) == 1
    # Same payload (same content hash) re-run -> 0 new rows.
    assert persist_scorecard(payload, source_tag) == 0
    assert _count(db_conn, source_tag) == 1
    # A CHANGED payload is a genuinely different run -> new row.
    changed = _payload()
    changed["rows"][0]["return_pct"] = 9.99
    assert persist_scorecard(changed, source_tag) == 1
    assert _count(db_conn, source_tag) == 2


def test_persist_accepts_json_string(db_conn, source_tag):
    import json

    inserted = persist_scorecard(json.dumps(_payload()), source_tag)
    assert inserted == 1


def test_persist_fail_loud_on_bad_payload(source_tag):
    # source_tag fixture re-enables persistence (pops the conftest opt-out).
    with pytest.raises(StatsPersistenceError):
        persist_scorecard({"no_rows_here": True}, source_tag)


def test_persist_fail_loud_on_connect_failure(monkeypatch, source_tag):
    monkeypatch.delenv("AYUMI_DISABLE_DB_PERSIST", raising=False)
    monkeypatch.setattr("tournament.stats_persistence.CREDSTORE_PATH", Path("/nonexistent/credstore"))
    monkeypatch.setenv("AYUMI_DATABASE_URL", "postgresql://ayumi_writer:wrong@127.0.0.1:5432/ayumi_market")
    with pytest.raises(StatsPersistenceError, match="connect failed"):
        persist_scorecard(_payload(), source_tag)


def test_resolve_connection_string_missing(monkeypatch):
    monkeypatch.delenv("AYUMI_DISABLE_DB_PERSIST", raising=False)
    monkeypatch.delenv("AYUMI_DATABASE_URL", raising=False)
    monkeypatch.setattr(
        "tournament.stats_persistence.CREDSTORE_PATH", Path("/nonexistent/credstore")
    )
    with pytest.raises(StatsPersistenceError, match="no connection string"):
        resolve_connection_string()


def test_explicit_optout_is_not_silent_error(monkeypatch, db_conn, source_tag):
    """AYUMI_DISABLE_DB_PERSIST=1 is an EXPLICIT skip: returns 0, writes nothing."""
    monkeypatch.setenv("AYUMI_DISABLE_DB_PERSIST", "1")
    assert persist_scorecard(_payload(), source_tag, conn=db_conn) == 0
    assert _count(db_conn, source_tag) == 0


def test_content_hash_stable_and_sensitive():
    a, b = _payload(), _payload()
    assert content_hash(a) == content_hash(b)
    b["rows"][0]["return_pct"] = 4.56
    assert content_hash(a) != content_hash(b)
