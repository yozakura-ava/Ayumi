"""H1 derivation unit tests (h1-refresh lane 2026-11-17).

Pure-unit: synthetic M15 CSV fixtures in tmp paths.  No live database, no
engine process, no network.  Mirrors tests/unit/test_m30_derivation.py for
the 4-bar hourly resample: aggregation exactness (OHLCV), sub-4-bar partial
honesty (3-bar and 1-bar buckets), fail-loud guards, E6 audit classification,
row conservation, and the byte-identical determinism AC.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "factory"))
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

import derive_m30_from_m15 as m30  # noqa: E402

HEADER = "Date,Open,High,Low,Close,Volume\n"


def _row(ts: str, o, h, l, c, v) -> str:
    return f"{ts},{o:g},{h:g},{l:g},{c:g},{v:g}\n"


def _slot_in_open(t: datetime) -> bool:
    """Normal FX week: weekend + daily maintenance slots absent."""
    return not (m30._slot_in_weekend(t) or m30._slot_in_maintenance(t))


@pytest.fixture()
def m15_csv(tmp_path: Path) -> Path:
    """Synthetic M15 source: a full open week bridging one weekend, with
    (a) mostly complete 4-bar hourly buckets, (b) one 3-bar partial
    (Friday 19:45 missing), (c) one 1-bar partial (Thursday 10:15/10:30/
    10:45 missing), (d) the intra-series weekend closure + daily
    maintenance gaps preserved for the E6 audit."""
    start = datetime(2026, 11, 9, 0, 0)  # Monday
    rows: list[str] = []
    t = start
    end = datetime(2026, 11, 16, 0, 0)  # next Monday 00:00 exclusive
    holes = {datetime(2026, 11, 13, 19, 45),   # Fri: 3-bar bucket at 19:00
             datetime(2026, 11, 12, 10, 15),   # Thu: 1-bar bucket at 10:00
             datetime(2026, 11, 12, 10, 30),
             datetime(2026, 11, 12, 10, 45)}
    while t < end:
        if _slot_in_open(t) and t not in holes:
            rows.append(_row(t.strftime("%Y-%m-%d %H:%M:%S"),
                             1.0 + t.minute / 100, 1.02, 0.99,
                             1.01 + (t.hour % 3) / 100, 100 + t.minute))
        t += timedelta(minutes=15)
    path = tmp_path / "TEST_M15_full.csv"
    path.write_text(HEADER + "".join(rows))
    return path


def _derive(m15_csv: Path, tmp_path: Path):
    out_dir = tmp_path / "out"
    receipt = m30.derive_symbol("TEST", m15_csv.parent, out_dir,
                                tf="H1",
                                now=datetime(2026, 11, 20, tzinfo=timezone.utc))
    bars = m30.read_m15(m15_csv)
    agg, stats = m30.aggregate_m30(bars, tf="H1")
    return receipt, out_dir, agg, stats


def test_four_bar_bucket_ohlcv_exact(m15_csv, tmp_path) -> None:
    """OHLCV aggregate: O=first open, H=max, L=min, C=last, V=sum."""
    bars = m30.read_m15(m15_csv)
    agg, stats = m30.aggregate_m30(bars, tf="H1")
    # the 00:00 bucket of Monday: bars at :00/:15/:30/:45
    b0 = agg[0]
    assert b0["time"] == datetime(2026, 11, 9, 0, 0)
    members = [ohlcv for ts, ohlcv in bars if ts < datetime(2026, 11, 9, 1, 0)]
    assert [ts for ts, _ in bars if ts < datetime(2026, 11, 9, 1, 0)] == [
        datetime(2026, 11, 9, 0, m) for m in (0, 15, 30, 45)]
    assert b0["open"] == members[0][0]
    assert b0["high"] == max(m[1] for m in members)
    assert b0["low"] == min(m[2] for m in members)
    assert b0["close"] == members[-1][3]
    assert b0["volume"] == sum(m[4] for m in members)
    assert b0["source_bars"] == 4


def test_partial_buckets_emitted_and_cited(m15_csv, tmp_path) -> None:
    """Sub-4-bar buckets are EMITTED from the bars present and counted —
    never invented, never dropped: one 3-bar (Fri 19:00) + one 1-bar
    (Thu 10:00)."""
    bars = m30.read_m15(m15_csv)
    agg, stats = m30.aggregate_m30(bars, tf="H1")
    fri = [b for b in agg if b["time"] == datetime(2026, 11, 13, 19, 0)]
    thu = [b for b in agg if b["time"] == datetime(2026, 11, 12, 10, 0)]
    assert len(fri) == 1 and fri[0]["source_bars"] == 3
    assert len(thu) == 1 and thu[0]["source_bars"] == 1
    assert stats["buckets_3bar"] == 1 and stats["buckets_1bar"] == 1
    assert stats.get("buckets_2bar", 0) == 0
    # row conservation in the 2bar*4+1bar style: 4*full + 3 + 1 == source
    assert sum(int(k.removeprefix("buckets_").removesuffix("bar")) * v
               for k, v in stats.items()) == len(bars)
    assert sum(stats.values()) == len(agg)


def test_weekend_and_maintenance_preserved(m15_csv, tmp_path) -> None:
    """No interpolation across weekend/maintenance: Saturday and Sunday
    carry zero buckets; maintenance slots stay absent."""
    bars = m30.read_m15(m15_csv)
    agg, _ = m30.aggregate_m30(bars, tf="H1")
    for b in agg:
        assert not m30._slot_in_weekend(b["time"])
        assert not m30._slot_in_maintenance(b["time"])


def test_fail_loud_guards(tmp_path, monkeypatch) -> None:
    """>4-bar bucket, duplicate timestamps, out-of-order source, and a
    non-M15-aligned label all fail loud before any write."""
    base = datetime(2026, 11, 9, 0, 0)

    def write(name: str, lines: list[str]) -> Path:
        p = tmp_path / name
        p.write_text(HEADER + "".join(lines))
        return p

    def m15_at(t: datetime) -> str:
        return _row(t.strftime("%Y-%m-%d %H:%M:%S"), 1, 1.1, 0.9, 1.05, 10)

    offset = write("offset.csv", [_row("2026-11-09 00:05:00", 1, 1.1, 0.9, 1.05, 10)])
    with pytest.raises(ValueError, match="not M15-aligned"):
        m30.aggregate_m30(m30.read_m15(offset), tf="H1")

    dup = write("dup.csv", [m15_at(base), m15_at(base)])
    with pytest.raises(ValueError, match="duplicate timestamp"):
        m30.read_m15(dup)

    ooo = write("ooo.csv", [m15_at(base + timedelta(minutes=15)), m15_at(base)])
    with pytest.raises(ValueError, match="out-of-order"):
        m30.read_m15(ooo)

    # >4 bars in one bucket (defensive guard: collapse five M15 bars of
    # consecutive hours into the same key)
    monkeypatch.setattr(m30, "_bucket_key_h1",
                        lambda ts: ts.replace(hour=0, minute=0, second=0,
                                              microsecond=0))
    with pytest.raises(ValueError, match="holds 5 M15 bars"):
        m30.aggregate_m30([(base + timedelta(hours=h), (1, 1, 1, 1, 1))
                           for h in range(5)], tf="H1")


def test_e6_audit_classification(m15_csv, tmp_path) -> None:
    """Audit cites weekend/maintenance class boundaries, reports freshness
    against the 48h gate (stale fixture -> fresh_within_gate False), and
    carries the partial-bucket citation block under the H1 schema."""
    receipt, out_dir, agg, stats = _derive(m15_csv, tmp_path)
    audit = json.loads(
        (out_dir / "audits" / "TEST_H1_derivation_audit.json").read_text())
    assert audit["schema"] == "h1_derivation_audit_v1"
    assert audit["timeframe"] == "H1"
    assert audit["derived_rows"] == len(agg)
    classes = audit["missing_slot_classification"]
    assert classes.get("weekend_closure", 0) > 0
    assert classes.get("daily_maintenance", 0) > 0
    assert audit["partial_buckets_cited"]["count"] == 2
    assert audit["partial_buckets_cited"]["fills"] == {
        "buckets_1bar": 1, "buckets_3bar": 1}
    assert audit["row_conservation"]["ok"] is True
    assert audit["row_conservation"]["max_bars_per_bucket"] == 4
    assert audit["freshness"]["fresh_within_gate"] is False
    assert audit["freshness"]["gate_hours"] == 48.0
    assert audit["source_rows"] > 0
    assert audit["derived_csv_sha256"] == receipt["derived_csv_sha256"]


def test_byte_identical_determinism(m15_csv, tmp_path) -> None:
    """AC: two independent derivations are byte-identical."""
    out1 = tmp_path / "run1"
    out2 = tmp_path / "run2"
    m30.derive_symbol("TEST", m15_csv.parent, out1, tf="H1",
                      now=datetime(2026, 11, 17, tzinfo=timezone.utc))
    m30.derive_symbol("TEST", m15_csv.parent, out2, tf="H1",
                      now=datetime(2026, 11, 18, tzinfo=timezone.utc))
    a = (out1 / "TEST_H1_full.csv").read_bytes()
    b = (out2 / "TEST_H1_full.csv").read_bytes()
    assert a == b
    audit = json.loads((out1 / "audits" / "TEST_H1_derivation_audit.json").read_text())
    assert audit["derived_csv_sha256"] == m30.sha256_file(out1 / "TEST_H1_full.csv")


def test_csv_format_matches_export_convention(m15_csv, tmp_path) -> None:
    """Emitted rows match the export_bars_csv.write_csv convention:
    header, %Y-%m-%d %H:%M:%S labels, %g numbers, atomic ordering; H1
    labels are hour-aligned :00 only."""
    receipt, out_dir, _, _ = _derive(m15_csv, tmp_path)
    text = (out_dir / "TEST_H1_full.csv").read_text().splitlines()
    assert text[0] == "Date,Open,High,Low,Close,Volume"
    stamps = [ln.split(",")[0] for ln in text[1:]]
    assert all(len(s) == 19 and s[13:16] == ":00" and s[16:] == ":00"
               for s in stamps)  # hour buckets, zeroed minutes+seconds
    assert stamps == sorted(stamps)


def test_engine_loader_reads_derived_csv(m15_csv, tmp_path) -> None:
    """The derived file round-trips through the factory's CsvDataLoader."""
    from forex_bot.backtest.data_loader import CsvDataLoader

    receipt, out_dir, _, _ = _derive(m15_csv, tmp_path)
    bars = CsvDataLoader().load(str(out_dir / "TEST_H1_full.csv"))
    assert len(bars) > 0
    deltas = {(b.time - a.time).total_seconds() / 60
              for a, b in zip(bars, bars[1:]) if b.time > a.time}
    assert 60 in deltas  # the H1 spacing is visible to infer_tf_minutes
    assert max(deltas) >= 60


def test_atr_summary_price_domain(m15_csv, tmp_path) -> None:
    """ATR14 summary is emitted (evidence for SYMBOL_ATR_BOUNDS on H1)."""
    receipt, out_dir, _, _ = _derive(m15_csv, tmp_path)
    atr = json.loads((out_dir / "TEST_H1_atr_summary.json").read_text())
    assert atr["timeframe"] == "H1"
    assert atr["atr14_wilder_price_domain"]["n"] > 0
    assert atr["atr14_wilder_price_domain"]["p50"] > 0
