"""Stageb determinism re-run duckdb reload regression (card ee2932e2, HR5 targeted).

Crash chain under test: replay._verify_determinism -> emission.run_cell_v2 ->
load_bars -> load_window -> MarketBars._read_duckdb raised
AttributeError 'NoneType' object has no attribute 'execute' because
run_replay closed the market source (replay.py ~line 200) BEFORE the
determinism pass. Fix: keep-open across passes (close moved after the last
bar-reading pass) + lazy re-connect in _read_duckdb over the SAME
sha-pinned snapshot file.

Pure-unit: synthetic scratch DuckDB fixture, NO live database, no engine
process, no docker.
"""

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("duckdb", reason="requires the engine venv (TEST_SCOPE_PY_PYTEST)")

REPO = Path(__file__).resolve().parents[1]
for _p in (str(REPO / "scripts"), str(REPO / "src"), str(REPO / "src" / "forex_bot")):
    if _p not in str(sys.path):
        sys.path.insert(0, _p)

# Pin synthetic windows BEFORE any stageb import (WINDOWS binds at import).
for _name, _val in (("RSI_IS_START", "2024-09-06"), ("RSI_IS_END", "2024-09-10"),
                    ("RSI_OOS_START", "2024-09-06"), ("RSI_OOS_END", "2024-09-10")):
    os.environ[_name] = _val

import duckdb  # noqa: E402
import rsi_cycle_runner_stageb as sb  # noqa: E402
from rsi_v2 import emission  # noqa: E402
from rsi_v2 import replay  # noqa: E402

UTC = timezone.utc
SYMBOL = "XAUUSD"
M15_START = datetime(2024, 9, 5, tzinfo=UTC)   # duckdb covers the IS window fully
H1_START = datetime(2024, 7, 1, tzinfo=UTC)    # EMA200 warmup depth for HTF features
END = datetime(2024, 9, 10, tzinfo=UTC)


def _build_scratch_db(db_path: Path) -> Path:
    """Scratch DuckDB with bars (M15+H1, flat prices: zero trades, fully
    deterministic payloads) and an empty gap_ledger."""
    con = duckdb.connect(str(db_path))
    con.execute(
        """CREATE TABLE bars (
               symbol VARCHAR NOT NULL, timeframe VARCHAR NOT NULL,
               timestamp_utc BIGINT NOT NULL,
               open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE,
               source VARCHAR NOT NULL DEFAULT 'live', quality_flags VARCHAR,
               updated_at TIMESTAMPTZ DEFAULT now(),
               PRIMARY KEY (symbol, timeframe, timestamp_utc))""")
    con.execute(
        """CREATE TABLE gap_ledger (
               symbol VARCHAR NOT NULL, timeframe VARCHAR NOT NULL,
               gap_start_ts BIGINT NOT NULL, gap_end_ts BIGINT NOT NULL,
               reason VARCHAR NOT NULL, status VARCHAR NOT NULL DEFAULT 'pending',
               detected_at TIMESTAMPTZ DEFAULT now(),
               PRIMARY KEY (symbol, timeframe, gap_start_ts, gap_end_ts))""")
    for tf, start, step in (("M15", M15_START, timedelta(minutes=15)),
                            ("H1", H1_START, timedelta(hours=1))):
        t = start
        while t < END:
            con.execute("INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'live', NULL, now())",
                        [SYMBOL, tf, int(t.timestamp()), 100.0, 100.5, 99.5, 100.0, 120.0])
            t += step
    con.close()
    return db_path


@pytest.fixture()
def scratch_db(tmp_path):
    return _build_scratch_db(tmp_path / "scratch_market.duckdb")


def _market(scratch_db):
    """Duckdb-snapshot MarketBars over the scratch fixture (snapshot lives in
    a tmp dir: read-only, no cross-test pollution)."""
    return sb.MarketBars(csv_root=scratch_db.parent, live_db=scratch_db,
                         snapshot_dir=scratch_db.parent / "snap")


def test_two_sequential_load_window_passes_identical_after_close(scratch_db):
    """THE regression: close() between passes must not crash pass 2 with
    AttributeError NoneType.execute; _read_duckdb lazily re-connects to the
    same sha-pinned snapshot and returns byte-identical bars."""
    m = _market(scratch_db)
    snap_sha_first = m.provenance["snapshot_sha256"]
    rows1, meta1 = m.load_window("M15", "2024-09-06", "2024-09-09", 5000)
    assert meta1["source_mode"] == "duckdb-snapshot"
    assert len(rows1) > 0

    m.close()
    assert m._con is None  # reproduce the pre-fix crash state

    rows2, meta2 = m.load_window("M15", "2024-09-06", "2024-09-09", 5000)
    assert m._con is not None  # lazily re-established
    assert m.provenance["snapshot_sha256"] == snap_sha_first
    assert [(b.time, b.open, b.high, b.low, b.close, b.volume) for b in rows1] == \
           [(b.time, b.open, b.high, b.low, b.close, b.volume) for b in rows2]
    assert meta2["bars_used"] == meta1["bars_used"]
    m.close()


def test_replay_determinism_pass_over_reconnected_market(scratch_db, tmp_path, monkeypatch):
    """Full runner path: run_replay with --verify-determinism semantics — the
    second (determinism) pass runs AFTER the first pass through the SAME
    market source and must succeed now, with the manifest written by the
    runner itself."""
    def factory():
        return _market(scratch_db)

    summary = replay.run_replay(
        requested_cells=[{"strategy_id": "lbo", "label": "", "diff": {},
                          "timeframe": "M15", "window": "IS"}],
        out_root=tmp_path, cap=60000, b0_manifest_path=None,
        market_factory=factory, verify_determinism=True)
    assert summary["verdict"] == "OK"
    assert summary["rerun"] == ["lbo@IS"]
    manifest_path = Path(summary["manifest_path"])
    assert manifest_path.name == "run_manifest.json"
    assert manifest_path.exists()  # written by the runner itself (AC3)


def test_failed_determinism_exits_without_manifest(scratch_db, tmp_path, monkeypatch):
    """Negative edge: byte drift on the determinism pass raises before the
    manifest write -> non-zero failure path, NO run_manifest.json."""
    calls = {"n": 0}
    real_json_bytes = emission.json_bytes

    def doctored_json_bytes(payload):
        # json_bytes is invoked ONLY inside _verify_determinism (the artifact
        # write path uses write_json_atomic), so every call here is a
        # determinism comparison: append drift -> first vs second differ.
        calls["n"] += 1
        return real_json_bytes(payload) + b"\x00drift"

    monkeypatch.setattr(emission, "json_bytes", doctored_json_bytes)
    with pytest.raises(RuntimeError, match="DETERMINISM FAILURE"):
        replay.run_replay(
            requested_cells=[{"strategy_id": "lbo", "label": "", "diff": {},
                              "timeframe": "M15", "window": "IS"}],
            out_root=tmp_path / "neg", cap=60000, b0_manifest_path=None,
            market_factory=lambda: _market(scratch_db), verify_determinism=True)
    runs = list((tmp_path / "neg").glob("*/run_manifest.json"))
    assert runs == [], "failed determinism check must NOT leave a manifest"


def test_read_duckdb_without_provenance_raises_loud(scratch_db, tmp_path):
    """A duckdb-source instance stripped of both connection and provenance
    must fail LOUD (SnapshotError), never AttributeError on None."""
    m = _market(scratch_db)
    m.close()
    m.provenance = None
    with pytest.raises(sb.SnapshotError):
        m._read_duckdb("M15", M15_START, END)
