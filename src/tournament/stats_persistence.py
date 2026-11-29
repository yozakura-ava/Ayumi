"""Thin fail-loud writer: persist rendered tournament scorecards to TimescaleDB.

Card ad7f1c7e-769f-4c6a-8d66-01446e87e299 (sprint 2026-10-24-ayumi-infra-restore c6).
Schema: migration 006_stats_persistence.sql (riko/DSR co-signed) — scorecard_runs
plus the scorecard_evals / trial_returns children for card 8320a1e9 (T6 DSR).

Design contract:
- THIN: one function, one table write, no retry / queue / buffering.
- FAIL LOUD: any persistence failure raises — never silently skipped.  The only
  skip is the EXPLICIT env opt-out ``AYUMI_DISABLE_DB_PERSIST=1`` (documented,
  deliberate, never implicit).
- IDEMPOTENT: ``content_hash`` (sha256 over the canonical payload) + the
  ``uq_scorecard_runs`` unique constraint make re-running the same scorecard a
  no-op (0 new rows).
- Credential: connection string from $AYUMI_DATABASE_URL or
  /etc/credstore/AYUMI_DATABASE_URL.  Never hardcoded, never committed.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import psycopg2

#: Default DSR gate label used when persisting evaluation rows (card 8320a1e9).
DEFAULT_GATE = "dsr_bh_fdr_selection_set"

#: Read order for the connection string.  Env first (tests/hermetic runs),
#: credstore second (host default).  Neither present -> RuntimeError.
CREDSTORE_PATH = Path("/etc/credstore/AYUMI_DATABASE_URL")


class StatsPersistenceError(RuntimeError):
    """Raised when a scorecard cannot be persisted.  Fail loud by contract."""


def resolve_connection_string() -> str:
    """Return the TimescaleDB connection string, or raise (fail loud)."""
    url = os.environ.get("AYUMI_DATABASE_URL", "").strip()
    if not url and CREDSTORE_PATH.exists():
        url = CREDSTORE_PATH.read_text(encoding="utf-8").strip()
    if not url:
        raise StatsPersistenceError(
            "stats persistence: no connection string — set $AYUMI_DATABASE_URL "
            f"or create {CREDSTORE_PATH}.  Refusing to silently skip persistence."
        )
    return url


def content_hash(payload: dict[str, Any]) -> str:
    """Stable sha256 over the canonical JSON form of a scorecard payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def persist_scorecard(
    payload: dict[str, Any] | str,
    source: str,
    conn: Any | None = None,
) -> int:
    """Persist every row of a rendered scorecard into ``scorecard_runs``.

    :param payload: rendered scorecard — the dict or JSON string produced by
        :func:`tournament.scorecard.render_scorecard_json`.
    :param source: provenance tag, e.g. ``tournament:sprintE:stage1``.
    :param conn: optional existing psycopg2 connection (tests); a new
        connection is opened and closed otherwise.
    :returns: number of NEW scorecard rows inserted (0 = idempotent re-run).
    :raises StatsPersistenceError: (or psycopg2 error) on ANY failure.
    """
    if os.environ.get("AYUMI_DISABLE_DB_PERSIST") == "1":
        # Explicit, documented opt-out — never a silent skip.
        return 0

    if isinstance(payload, (str, bytes)):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise StatsPersistenceError(
            f"stats persistence: expected scorecard dict/JSON, got {type(payload).__name__}"
        )

    rows = payload.get("rows")
    if not isinstance(rows, list) or not rows:
        raise StatsPersistenceError("stats persistence: scorecard payload has no 'rows' list")

    harness_meta = (payload.get("meta") or {}).get("harness_meta") or {}
    digest = content_hash(payload)

    insert = """
        INSERT INTO scorecard_runs
            (source, strategy_id, symbol, timeframe,
             window_start, window_end, metrics, payload, content_hash)
        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)
        ON CONFLICT (source, strategy_id, symbol, timeframe, content_hash)
        DO NOTHING
    """

    own_conn = conn is None
    if own_conn:
        try:
            conn = psycopg2.connect(resolve_connection_string())
        except Exception as exc:  # fail loud: surface the driver error
            raise StatsPersistenceError(f"stats persistence: DB connect failed: {exc}") from exc
    try:
        inserted = 0
        with conn.cursor() as cur:
            for row in rows:
                cur.execute(
                    insert,
                    (
                        source,
                        row["strategy_id"],
                        row["symbol"],
                        row["timeframe"],
                        harness_meta.get("start_date"),
                        harness_meta.get("end_date"),
                        json.dumps(row, sort_keys=True, default=str),
                        json.dumps(payload, sort_keys=True, default=str),
                        digest,
                    ),
                )
                inserted += cur.rowcount
        conn.commit()
        return inserted
    except Exception as exc:
        conn.rollback()
        raise StatsPersistenceError(f"stats persistence: write failed: {exc}") from exc
    finally:
        if own_conn and conn is not None:
            conn.close()
