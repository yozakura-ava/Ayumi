"""HR5 scoped tests for scripts/migrate_bars_central.py (card 97b5a853).

Covers parse/dedup/count logic only — no DB access. Runnable under pytest OR
plain python3 (env without pytest; see run_all()).
"""
import csv
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts"))
import migrate_bars_central as m  # noqa: E402


def test_parse_filename_valid():
    assert m.parse_filename(Path("XAUUSD_H1_full.csv")) == ("XAUUSD", "H1")
    assert m.parse_filename(Path("EURUSD_M5_full.csv")) == ("EURUSD", "M5")
    assert m.parse_filename(Path("USDCAD_D1.csv")) == ("USDCAD", "D1")


def test_parse_filename_rejects():
    for bad in ("junk.csv", "xau_usd_H1_full.csv", "XAUUSD_H7_full.csv"):
        try:
            m.parse_filename(Path(bad))
        except ValueError:
            pass
        else:
            raise AssertionError(f"should reject {bad}")


def test_parse_ts_formats():
    with_s = m.parse_ts("2025-12-18 11:00:00")
    no_s = m.parse_ts("2025-08-29 10:45")
    assert with_s.tzinfo is timezone.utc and no_s.tzinfo is timezone.utc
    assert no_s == datetime(2025, 8, 29, 10, 45, tzinfo=timezone.utc)
    try:
        m.parse_ts("18/12/2025")
    except ValueError:
        pass
    else:
        raise AssertionError("should reject foreign format")


def _row(d, o, h, l, c, v):
    return {"Date": d, "Open": o, "High": h, "Low": l, "Close": c, "Volume": v}


def test_parse_bar_good_and_bad():
    good = m.parse_bar(_row("2025-08-29 10:45", "1.16697", "1.1670", "1.1667", "1.16684", "215"))
    assert good is not None and good[0] == datetime(2025, 8, 29, 10, 45, tzinfo=timezone.utc)
    assert m.parse_bar(_row("bad-date", "1", "1", "1", "1", "1")) is None
    assert m.parse_bar(_row("2025-08-29 10:45", "x", "1", "1", "1", "1")) is None
    # high below close -> OHLC invalid
    assert m.parse_bar(_row("2025-08-29 10:45", "1.1", "1.0", "0.9", "1.2", "1")) is None
    # low above open
    assert m.parse_bar(_row("2025-08-29 10:45", "1.0", "1.2", "1.1", "1.05", "1")) is None


def test_discover_files_and_dedup_accounting(tmp=None):
    import tempfile
    tmp = tmp or Path(tempfile.mkdtemp())
    (tmp / "market_bars").mkdir(parents=True, exist_ok=True)
    (tmp / "market_bars_deep").mkdir(parents=True, exist_ok=True)
    header = "Date,Open,High,Low,Close,Volume\r\n"
    (tmp / "market_bars" / "XAUUSD_H1_full.csv").write_text(header + "2025-01-02 01:00,1,2,0.5,1.5,10\r\n")
    (tmp / "market_bars_deep" / "XAUUSD_H1_full.csv").write_text(
        header + "2025-01-02 01:00,1,2,0.5,1.5,10\n2025-01-02 02:00,1.5,2.5,1,2,20\n")
    files = m.discover_files(tmp)
    assert [f.name for f in files] == ["XAUUSD_H1_full.csv"] * 2  # same name in both dirs
    # Simulate PK dedup: first file inserts 1; second file's shared bar conflicts.
    seen = set()
    inserted_total = 0
    read_total = 0
    for path in files:
        sym, tf = m.parse_filename(path)
        assert (sym, tf) == ("XAUUSD", "H1")
        with path.open(newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                read_total += 1
                bar = m.parse_bar(row)
                if bar and bar[0] not in seen:
                    seen.add(bar[0])
                    inserted_total += 1
    assert read_total == 3 and inserted_total == 2  # 1 dedup skip across files


def test_log_row_counts_shape():
    s = m.FileStats(path=Path("XAUUSD_H1_full.csv"), symbol="XAUUSD", timeframe="H1",
                    rows_read=10, rows_bad=1,
                    ts_min=datetime(2025, 1, 1, tzinfo=timezone.utc),
                    ts_max=datetime(2025, 2, 1, tzinfo=timezone.utc))
    import json as _json
    payload = _json.dumps({s.path.name: {"rows_read": s.rows_read, "rows_bad": s.rows_bad}})
    parsed = _json.loads(payload)
    assert parsed["XAUUSD_H1_full.csv"]["rows_read"] == 10


def run_all():
    g = dict(globals())
    tests = [(k, v) for k, v in g.items() if k.startswith("test_") and callable(v)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {exc!r}")
    print(f"{len(tests)} tests, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run_all())
