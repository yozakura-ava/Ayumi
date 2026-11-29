"""Targeted tests for the daily market_bars updater (card 2b270de6).

Covers the two card ACs:
- AC3a gap/freshness detection (pure gate logic + alert writing)
- AC3b idempotency of the market_bars upsert against the live TimescaleDB
  (test rows use a reserved symbol and are deleted in a finally block).
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from backfill_bars_to_timescaledb import BROKER, upsert_bars  # noqa: E402
from update_market_bars import (  # noqa: E402
    detect_stale,
    staleness_hours,
    write_freshness_alert,
)

TEST_SYMBOL = "__TEST_UPDATER__"


# ---------------------------------------------------------------------------
# Gap / freshness detection (pure logic)
# ---------------------------------------------------------------------------


def test_staleness_hours_none_when_no_bars():
    now = datetime.now(timezone.utc)
    assert staleness_hours(None, now) is None


def test_detect_stale_fresh_within_48h():
    now = datetime(2026, 10, 26, 18, 0, tzinfo=timezone.utc)
    latest = {(TEST_SYMBOL, "M1"): now - timedelta(hours=10)}
    assert detect_stale(latest, now) == []


def test_detect_stale_breach_beyond_48h():
    now = datetime(2026, 10, 26, 18, 0, tzinfo=timezone.utc)
    latest = {(TEST_SYMBOL, "M1"): now - timedelta(hours=49)}
    stale = detect_stale(latest, now)
    assert len(stale) == 1
    sym, tf, age = stale[0]
    assert (sym, tf) == (TEST_SYMBOL, "M1")
    assert age == pytest.approx(49.0)


def test_detect_stale_no_bars_is_breach():
    now = datetime(2026, 10, 26, 18, 0, tzinfo=timezone.utc)
    stale = detect_stale({(TEST_SYMBOL, "H1"): None}, now)
    assert stale == [(TEST_SYMBOL, "H1", None)]


def test_detect_stale_naive_timestamp_treated_as_utc():
    now = datetime(2026, 10, 26, 18, 0, tzinfo=timezone.utc)
    naive_latest = (now - timedelta(hours=1)).replace(tzinfo=None)
    assert detect_stale({(TEST_SYMBOL, "M5"): naive_latest}, now) == []


def test_freshness_alert_written_fail_loud(tmp_path):
    alerts = tmp_path / "alerts.jsonl"
    now = datetime(2026, 10, 26, 18, 0, tzinfo=timezone.utc)
    write_freshness_alert([(TEST_SYMBOL, "M1", 50.0)], alerts_path=alerts, now=now)
    entry = json.loads(alerts.read_text().splitlines()[-1])
    assert entry["source"] == "update_market_bars"
    assert entry["severity"] == "HIGH"
    assert entry["category"] == "market_bars_freshness_breach"
    assert entry["stale"] == [
        {"symbol": TEST_SYMBOL, "timeframe": "M1", "staleness_hours": 50.0}
    ]


# ---------------------------------------------------------------------------
# Idempotency: upsert twice -> row count unchanged (live DB, test rows cleaned)
# ---------------------------------------------------------------------------


def _db_conn():
    sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
    from backfill_bars_to_timescaledb import get_db_conn

    return get_db_conn()


@pytest.mark.skipif(
    not (Path("/etc/credstore/AYUMI_DATABASE_URL").exists()),
    reason="TimescaleDB DSN not available",
)
def test_upsert_bars_idempotent():
    """PK (symbol,timeframe,broker,open_time): re-upserting the same bars must
    not duplicate rows. Test rows are deleted afterwards."""
    base = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
    bars = [
        {
            "timestamp": base + timedelta(minutes=i),
            "close_time": base + timedelta(minutes=i + 1),
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.5,
            "volume": 7,
        }
        for i in range(5)
    ]
    conn = _db_conn()
    try:
        n1 = upsert_bars(conn, TEST_SYMBOL, "M1", bars)
        upsert_bars(conn, TEST_SYMBOL, "M1", bars)  # identical replay
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM market_bars WHERE symbol=%s AND broker=%s",
                (TEST_SYMBOL, BROKER),
            )
            count = cur.fetchone()[0]
            cur.execute(
                "SELECT COUNT(DISTINCT open_time) FROM market_bars "
                "WHERE symbol=%s AND broker=%s",
                (TEST_SYMBOL, BROKER),
            )
            distinct = cur.fetchone()[0]
        assert n1 == len(bars)
        assert count == len(bars), "duplicate rows created on replay"
        assert distinct == count, "PK violated: duplicate open_time values"
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM market_bars WHERE symbol=%s AND broker=%s", (TEST_SYMBOL, BROKER))
        conn.commit()
        conn.close()
