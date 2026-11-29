"""M30 derivation unit tests (card 211aed5f, HR5 targeted).

Pure-unit: synthetic M15 CSV fixtures in tmp paths.  No live database, no
engine process, no network.  Covers aggregation exactness (OHLCV), partial
1-bar bucket honesty, fail-loud source guards, E6 audit classification on
the derived series, and the byte-identical determinism AC.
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
    (a) complete 2-bar buckets, (b) one partial 1-bar bucket (a hole right
    before the weekend close), (c) the intra-series weekend closure (Fri
    20:00 -> Sun 23:00, winter model) + daily maintenance gaps preserved
    so the E6 audit sees both classes inside the data range."""
    start = datetime(2026, 11, 9, 0, 0)  # Monday
    rows: list[str] = []
    t = start
    end = datetime(2026, 11, 16, 0, 0)  # next Monday 00:00 exclusive
    hole = datetime(2026, 11, 13, 19, 15)  # Friday: 1-bar bucket at 19:00
    while t < end:
        if _slot_in_open(t) and t != hole:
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
                                now=datetime(2026, 11, 20, tzinfo=timezone.utc))
    bars = m30.read_m15(m15_csv)
    agg, stats = m30.aggregate_m30(bars)
    return receipt, out_dir, agg, stats


def test_two_bar_bucket_ohlcv_exact(m15_csv, tmp_path) -> None:
    """OHLCV aggregate: O=first open, H=max, L=min, C=last, V=sum."""
    bars = m30.read_m15(m15_csv)
    agg, stats = m30.aggregate_m30(bars)
    # the 00:00 bucket of Monday: bars at 00:00 and 00:15
    b0 = agg[0]
    assert b0["time"] == datetime(2026, 11, 9, 0, 0)
    members = [ohlcv for ts, ohlcv in bars if ts < datetime(2026, 11, 9, 0, 30)]
    assert [ts for ts, _ in bars if ts < datetime(2026, 11, 9, 0, 30)] == [
        datetime(2026, 11, 9, 0, 0), datetime(2026, 11, 9, 0, 15)]
    assert b0["open"] == members[0][0]
    assert b0["high"] == max(m[1] for m in members)
    assert b0["low"] == min(m[2] for m in members)
    assert b0["close"] == members[-1][3]
    assert b0["volume"] == sum(m[4] for m in members)
    assert b0["source_bars"] == 2


def test_partial_bucket_emitted_and_cited(m15_csv, tmp_path) -> None:
    """The engineered Friday hole (19:15 missing) leaves the 19:00 bucket
    with exactly 1 bar: it is EMITTED from the bar present and counted —
    never invented, never dropped."""
    bars = m30.read_m15(m15_csv)
    agg, stats = m30.aggregate_m30(bars)
    partial = [b for b in agg if b["time"] == datetime(2026, 11, 13, 19, 0)]
    assert len(partial) == 1
    assert partial[0]["source_bars"] == 1
    assert stats["buckets_1bar"] == 1
    # no other partials: every other bucket carries both M15 bars
    assert sum(1 for b in agg if b["source_bars"] == 2) == stats["buckets_2bar"]


def test_weekend_and_maintenance_preserved(m15_csv, tmp_path) -> None:
    """No interpolation across weekend/maintenance: Saturday and Sunday
    carry zero buckets; maintenance slots stay absent."""
    bars = m30.read_m15(m15_csv)
    agg, _ = m30.aggregate_m30(bars)
    for b in agg:
        assert not m30._slot_in_weekend(b["time"])
        assert not m30._slot_in_maintenance(b["time"])


def test_fail_loud_guards(tmp_path, monkeypatch) -> None:
    """>2-bar bucket, duplicate timestamps, out-of-order source, and a
    non-M15-aligned label all fail loud before any write."""
    base = datetime(2026, 11, 9, 0, 0)

    def write(name: str, lines: list[str]) -> Path:
        p = tmp_path / name
        p.write_text(HEADER + "".join(lines))
        return p

    def m15_at(t: datetime) -> str:
        return _row(t.strftime("%Y-%m-%d %H:%M:%S"), 1, 1.1, 0.9, 1.05, 10)

    # a :05-offset label alone parses fine but is rejected at bucketing
    offset = write("offset.csv", [_row("2026-11-09 00:05:00", 1, 1.1, 0.9, 1.05, 10)])
    with pytest.raises(ValueError, match="not M15-aligned"):
        m30.aggregate_m30(m30.read_m15(offset))

    dup = write("dup.csv", [m15_at(base), m15_at(base)])
    with pytest.raises(ValueError, match="duplicate timestamp"):
        m30.read_m15(dup)

    ooo = write("ooo.csv", [m15_at(base + timedelta(minutes=15)), m15_at(base)])
    with pytest.raises(ValueError, match="out-of-order"):
        m30.read_m15(ooo)

    # >2 bars in one bucket (defensive guard: collapse the bucket key so
    # :15/:30 land in the :00 bucket alongside the first label)
    monkeypatch.setattr(m30, "_bucket_key",
                        lambda ts: ts.replace(minute=0, second=0, microsecond=0))
    with pytest.raises(ValueError, match="holds 3 M15 bars"):
        m30.aggregate_m30([(base, (1, 1, 1, 1, 1)),
                           (base + timedelta(minutes=15), (1, 1, 1, 1, 1)),
                           (base + timedelta(minutes=30), (1, 1, 1, 1, 1))])


def test_e6_audit_classification(m15_csv, tmp_path) -> None:
    """Audit cites weekend/maintenance class boundaries, reports freshness
    against the 48h gate (stale fixture -> fresh_within_gate False), and
    carries the partial-bucket citation block."""
    receipt, out_dir, agg, stats = _derive(m15_csv, tmp_path)
    audit = json.loads(
        (out_dir / "audits" / "TEST_M30_derivation_audit.json").read_text())
    assert audit["schema"] == "m30_derivation_audit_v1"
    assert audit["derived_rows"] == len(agg)
    classes = audit["missing_slot_classification"]
    assert classes.get("weekend_closure", 0) > 0
    assert classes.get("daily_maintenance", 0) > 0
    # the engineered single-bucket hole is cited as partial, not invented
    assert audit["partial_buckets_cited"]["count"] == 1
    assert audit["freshness"]["fresh_within_gate"] is False
    assert audit["freshness"]["gate_hours"] == 48.0
    assert audit["source_rows"] > 0
    assert audit["derived_csv_sha256"] == receipt["derived_csv_sha256"]


def test_byte_identical_determinism(m15_csv, tmp_path) -> None:
    """AC: two independent derivations are byte-identical."""
    out1 = tmp_path / "run1"
    out2 = tmp_path / "run2"
    m30.derive_symbol("TEST", m15_csv.parent, out1,
                      now=datetime(2026, 11, 17, tzinfo=timezone.utc))
    m30.derive_symbol("TEST", m15_csv.parent, out2,
                      now=datetime(2026, 11, 18, tzinfo=timezone.utc))
    a = (out1 / "TEST_M30_full.csv").read_bytes()
    b = (out2 / "TEST_M30_full.csv").read_bytes()
    assert a == b
    # and the audit CSV sha pins match those bytes
    audit = json.loads((out1 / "audits" / "TEST_M30_derivation_audit.json").read_text())
    assert audit["derived_csv_sha256"] == m30.sha256_file(out1 / "TEST_M30_full.csv")


def test_csv_format_matches_export_convention(m15_csv, tmp_path) -> None:
    """Emitted rows match the export_bars_csv.write_csv convention:
    header, %Y-%m-%d %H:%M:%S labels, %g numbers, atomic ordering."""
    receipt, out_dir, _, _ = _derive(m15_csv, tmp_path)
    text = (out_dir / "TEST_M30_full.csv").read_text().splitlines()
    assert text[0] == "Date,Open,High,Low,Close,Volume"
    stamps = [ln.split(",")[0] for ln in text[1:]]
    assert all(len(s) == 19 and s[14:15] in ("0", "3") and s[15] == "0"
               and s[16:] == ":00" for s in stamps)  # :00/:30 buckets, zeroed seconds
    assert stamps == sorted(stamps)


def test_engine_loader_reads_derived_csv(m15_csv, tmp_path) -> None:
    """The derived file round-trips through the factory's CsvDataLoader."""
    from forex_bot.backtest.data_loader import CsvDataLoader

    receipt, out_dir, _, _ = _derive(m15_csv, tmp_path)
    bars = CsvDataLoader().load(str(out_dir / "TEST_M30_full.csv"))
    assert len(bars) > 0
    deltas = {(b.time - a.time).total_seconds() / 60
              for a, b in zip(bars, bars[1:]) if b.time > a.time}
    assert 30 in deltas  # the M30 spacing is visible to infer_tf_minutes
    assert max(deltas) >= 30


def test_atr_summary_price_domain(m15_csv, tmp_path) -> None:
    """ATR14 summary is emitted (evidence for SYMBOL_ATR_BOUNDS on M30)."""
    receipt, out_dir, _, _ = _derive(m15_csv, tmp_path)
    atr = json.loads((out_dir / "TEST_M30_atr_summary.json").read_text())
    assert atr["timeframe"] == "M30"
    assert atr["atr14_wilder_price_domain"]["n"] > 0
    assert atr["atr14_wilder_price_domain"]["p50"] > 0
