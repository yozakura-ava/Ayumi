"""H1 snapshot-export unit tests (card 211aed5f, HR5 targeted).

Pure-unit: synthetic duckdb fixture in a tmp path (NO live database, engine
untouched).  The torn-guard/WAL-replay machinery itself is covered by
tests/unit/test_stageb_duckdb_direct.py (the ddc7e36f pattern this script
reuses verbatim); here we cover the export wiring: row fetch + ms/dup
defusal, CSV format parity with export_bars_csv, honest admission verdicts
(below-floor majors, scoreable-but-thin XAUUSD), and provenance pinning.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("duckdb", reason="requires the engine venv (TEST_SCOPE_PY_PYTEST)")

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "factory"))
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

import duckdb  # noqa: E402

import export_h1_from_snapshot as hx  # noqa: E402

UTC = timezone.utc
H1_FLOOR = 8_000


def _mk_snapshot_db(tmp_path: Path, symbols: tuple[str, ...] = ("TESTA", "TESTB")) -> Path:
    """Synthetic `bars` table matching the live DDL shape (subset used)."""
    path = tmp_path / "fixture_market.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE bars(symbol VARCHAR, timeframe VARCHAR, timestamp_utc BIGINT, "
        "open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE, "
        "source VARCHAR DEFAULT('live') NOT NULL, quality_flags VARCHAR)")
    base = datetime(2026, 6, 29, tzinfo=UTC)
    rows = []
    for sym in symbols:
        t = base
        for i in range(48):  # two days of H1 slots
            if t.weekday() < 5:  # skip a weekend-ish stretch
                rows.append((sym, "H1", int(t.timestamp()), 1.0 + i / 100,
                             1.02 + i / 100, 0.99, 1.01, 100 + i, "live", None))
            t += timedelta(hours=1)
    # defusal cases on TESTA: one ms-epoch row, one duplicate second-row
    rows.append(("TESTA", "H1", int(base.timestamp()) * 1000, 9.9, 9.9, 9.9, 9.9, 1, "live", None))
    con.executemany("INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    con.close()
    return path


class _FakeCon:
    """Unused stand-in kept out: fetch paths use the real duckdb fixture."""


def test_fetch_h1_defuses_ms_and_dups(tmp_path) -> None:
    """ms-epoch row normalizes back onto an existing second-epoch slot and
    is dropped as a duplicate (first occurrence survives — never 9.9)."""
    db = _mk_snapshot_db(tmp_path)
    con = duckdb.connect(str(db), read_only=True)
    bars, info = hx.fetch_h1(con, "TESTA")
    con.close()
    assert info["ms_epoch_rows_normalized"] == 1
    assert info["duplicates_dropped"] == 1
    assert info["rows"] == info["unique"] + info["duplicates_dropped"]
    ts_list = [b["ts"] for b in bars]
    assert ts_list == sorted(ts_list)
    assert all(ts < 10_000_000_000 for ts in ts_list)  # all seconds now
    assert bars[0]["open"] == 1.0  # the ms twin did NOT overwrite bar 0


def test_export_writes_csv_and_honest_audit(tmp_path) -> None:
    db = _mk_snapshot_db(tmp_path)
    con = duckdb.connect(str(db), read_only=True)
    out_dir = tmp_path / "out"
    prov = {"snapshot_path": str(db), "snapshot_sha256": "f" * 64,
            "snapshot_bytes": 123, "snapshot_taken_at": "2026-11-17T00:00:00",
            "torn_snapshot_guard": {"attempts_used": 1, "torn": False},
            "checkpointed": True}
    audit = hx.export_symbol(con, "TESTA", out_dir, H1_FLOOR, prov, force=True)
    con.close()
    text = (out_dir / "TESTA_H1_full.csv").read_text().splitlines()
    assert text[0] == "Date,Open,High,Low,Close,Volume"
    assert len(text) - 1 == audit["rows"]["unique"]
    # UTC wall labels in the export convention
    first_stamp = datetime.strptime(text[1].split(",")[0], "%Y-%m-%d %H:%M:%S")
    assert first_stamp == datetime(2026, 6, 29, 0, 0)
    # a 2-day fixture (~48 bars) is FAR below the 8k floor -> honest FAIL
    sc = audit["scoreability"]
    assert sc["admission_pass"] is False
    assert sc["verdict"].startswith("below_floor_not_scoreable")
    assert audit["snapshot_provenance"]["snapshot_sha256"] == "f" * 64
    # sidecar audit JSON exists and pins the CSV sha
    side = json.loads((out_dir / "audits" / "TESTA_H1_export_audit.json").read_text())
    assert side["exported_csv_sha256"] == audit["exported_csv_sha256"]
    assert side["covered_window_utc"]["first"].startswith("2026-06-29")


def test_export_refuses_clobber_without_force(tmp_path) -> None:
    db = _mk_snapshot_db(tmp_path)
    con = duckdb.connect(str(db), read_only=True)
    out_dir = tmp_path / "out"
    prov = {"snapshot_sha256": "0" * 64}
    hx.export_symbol(con, "TESTA", out_dir, H1_FLOOR, prov, force=True)
    with pytest.raises(FileExistsError):
        hx.export_symbol(con, "TESTA", out_dir, H1_FLOOR, prov, force=False)
    con.close()


def test_scoreability_math() -> None:
    """Below-floor -> not scoreable; 15,003 bars (tracked XAUUSD H1) ->
    scoreable but thin: 12,003 WF bars, 2,400-bar windows, 360-bar tests."""
    low = hx.scoreability(2_591, H1_FLOOR)
    assert low["admission_pass"] is False
    assert low["verdict"].startswith("below_floor_not_scoreable")

    thin = hx.scoreability(15_003, H1_FLOOR)
    assert thin["admission_pass"] is True
    assert thin["holdout_bars"] == 3_000
    assert thin["wf_bars"] == 12_003
    assert thin["window_bars"] == 2_400
    assert thin["test_bars_per_window"] == 360
    assert thin["verdict"].startswith("scoreable_but_thin")

    deep = hx.scoreability(50_000, H1_FLOOR)
    assert deep["admission_pass"] is True
    assert deep["window_bars"] == 50_000 * 0.8 // 5
    assert deep["verdict"].startswith("scoreable")


def test_write_csv_convention(tmp_path) -> None:
    bars = [{"ts": 0, "open": 1.0, "high": 1.5, "low": 0.5, "close": 1.25,
             "volume": 0}]  # epoch 0 -> 1970-01-01 00:00:00 UTC
    p = tmp_path / "X.csv"
    hx.write_csv(p, bars)
    lines = p.read_text().splitlines()
    assert lines[0] == "Date,Open,High,Low,Close,Volume"
    assert lines[1] == "1970-01-01 00:00:00,1,1.5,0.5,1.25,0"
