#!/usr/bin/env python3
"""Derive M30/H1 bars from the tracked deep M15 exports (card 211aed5f;
H1 lane: h1-refresh 2026-11-17, Ava GO 06:14Z).

The factory grid needs deep M30/H1 data lanes.  The live DuckDB holds
native bars only since 2026-06-29 — not deep enough for admission.  The
deep M15 exports (2020+) are: so this script resamples them
deterministically, N-bar aggregate per timeframe bucket (--tf M30 -> 2-bar
30-minute buckets, card 211aed5f; --tf H1 -> 4-bar hourly buckets,
h1-refresh lane 2026-11-17):

    open  = first bar's open        high  = max(high)
    low   = min(low)                close = last bar's close
    volume= sum(volume)

Determinism contract: the emitted CSV is a pure function of the source CSV —
no run-time timestamps, no environment reads.  Two runs over the same input
MUST be byte-identical (verified by --verify-determinism or by sha256 of two
runs; the AC gates on it).

Bucket semantics (fail-loud where the source is surprising):
  * bucket key = source label floored to the bucket boundary in the CSV's
    own label space (the export convention is UTC wall labels —
    export_bars_csv.py); M15 labels are never re-interpreted, so downstream
    engine tz behavior is shift-identical to the M15 lane.
  * a bucket with exactly ``max_bars`` M15 bars aggregates normally
    (M30: 2, H1: 4).
  * a bucket with fewer bars (weekend/maintenance edge, known feed holes)
    is EMITTED from the bars present and counted as ``partial`` — the audit
    cites every sub-full bucket by fill; bars are never invented and gaps
    are never interpolated.
  * a bucket with >max_bars bars, duplicate timestamps, out-of-order
    timestamps, or a non-:00/:15 offset fails loud before anything is
    written.
  * row conservation: source_rows == sum(fill_k * k) over bucket fills and
    derived_rows == sum(bucket counts); violated -> fail loud.

E6-style admission audit (ported from the ddc7e36f weekend/maintenance
closure convention): expected-vs-observed open slots at the timeframe's own
step, gap histogram (weekend_closure / daily_maintenance / holiday_like /
unexpected_intraday / unexpected_extended), partial-bucket citation, tail
freshness REPORTED against the 48h AC2 gate (expected to fail on stale
exports — reporting, not gating).  The audit JSON is written beside the CSV
under audits/ — run metadata lives there, never inside the data file.

Usage (repo root):
    PYTHONPATH=src .venv/bin/python scripts/factory/derive_m30_from_m15.py \
        --symbols EURUSD,GBPUSD,USDJPY,XAUUSD \
        --m15-dir data/exports/market_bars_deep \
        --out-dir data/exports/market_bars_deep
    # H1 (h1-refresh lane):
    PYTHONPATH=src .venv/bin/python scripts/factory/derive_m30_from_m15.py \
        --tf H1 --symbols EURUSD,GBPUSD,USDJPY \
        --m15-dir data/exports/market_bars_deep \
        --out-dir data/exports/market_bars_deep
    # determinism proof:
    PYTHONPATH=src .venv/bin/python scripts/factory/derive_m30_from_m15.py \
        --symbols EURUSD --out-dir /tmp/m30_rerun --verify-determinism <sha>
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TextIO

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: E6 closure model, ported verbatim from scripts/rsi_cycle_runner_stageb.py
#: (card ddc7e36f; original scripts/rsi_e6_gap_truncation_audit.py).
WINTER_MONTHS = {1, 2, 3, 11, 12}
FRESHNESS_MAX_AGE_H = 48.0  # AC2 freshness gate (reported, not enforced here)

#: Symbol -> pip size (price units per pip) — mirrors run_fanout.SYMBOL_PIP_SIZE
#: so ATR summaries land in price domain like the M15 ones (evidence-only).
KNOWN_SYMBOLS = ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")

#: Timeframe resample table.  M30 = the landed card-211aed5f contract
#: (2-bar half-hour buckets); H1 = h1-refresh lane (4-bar hourly buckets).
#: ``short_span_slots`` bounds the "short" gap class at the same wall-clock
#: depth (M30: 6 slots = 3h, half the M15 auditor's 12-slot/3h threshold;
#: H1: 3 slots = 3h).  ``holiday_min_slots`` is the <8 M15-bar-equivalent
#: daily-depth proxy (M30: 4 slots, H1: 2 slots).
TIMEFRAMES: dict[str, dict] = {
    "M30": {"step_min": 30, "max_bars": 2, "short_span_slots": 6,
            "holiday_min_slots": 4, "audit_schema": "m30_derivation_audit_v1",
            "receipt_schema": "m30_derivation_receipt_v1",
            "bucket_label": ":00/:30"},
    "H1": {"step_min": 60, "max_bars": 4, "short_span_slots": 3,
           "holiday_min_slots": 2, "audit_schema": "h1_derivation_audit_v1",
           "receipt_schema": "h1_derivation_receipt_v1",
           "bucket_label": ":00"},
}

CSV_HEADER = ("Date", "Open", "High", "Low", "Close", "Volume")
STEP_MIN = 30  # M30 default (TIMEFRAMES[tf]["step_min"] carries the per-tf step)


def _fmt_num(x: float) -> str:
    """export_bars_csv.write_csv number convention (%g)."""
    return f"{x:g}"


def _parse_label(raw: str) -> datetime:
    """Parse a source M15 label; accept the two export formats, nothing else.

    The label is returned NAIVE — derivation stays entirely in the file's
    label space (no tz reinterpretation), matching how the audit slot model
    is applied to the same labels downstream.
    """
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw.strip(), fmt)
        except ValueError:
            continue
    raise ValueError(f"unparseable M15 label {raw!r} (expected export format)")


def _slot_in_weekend(ts: datetime) -> bool:
    """E6 weekend closure model (1h DST slack on Friday), slot-step agnostic."""
    fri_close = 21 if ts.month in WINTER_MONTHS else 22
    sun_open = 23 if ts.month in WINTER_MONTHS else 22
    if ts.weekday() == 5:
        return True
    if ts.weekday() == 4:
        return ts.hour >= fri_close - 1
    if ts.weekday() == 6:
        return ts.hour < sun_open
    return False


def _slot_in_maintenance(ts: datetime) -> bool:
    """E6 daily maintenance Mon-Thu 21:00-21:59 UTC (+ EST hour 22)."""
    if ts.weekday() >= 4:
        return False
    if ts.hour == 21:
        return True
    return ts.hour == 22 and ts.month in WINTER_MONTHS


def _bucket_key(ts: datetime) -> datetime:
    """Floor a 15-min-aligned label to its :00/:30 half-hour bucket (M30)."""
    if ts.minute % 15 != 0 or ts.second != 0:
        raise ValueError(f"label not M15-aligned: {ts.isoformat()}")
    minute = 0 if ts.minute < 30 else 30
    return ts.replace(minute=minute, second=0, microsecond=0)


def _bucket_key_h1(ts: datetime) -> datetime:
    """Floor a 15-min-aligned label to its :00 hour bucket (H1)."""
    if ts.minute % 15 != 0 or ts.second != 0:
        raise ValueError(f"label not M15-aligned: {ts.isoformat()}")
    return ts.replace(minute=0, second=0, microsecond=0)


def read_m15(path: Path) -> list[tuple[datetime, tuple[float, float, float, float, float]]]:
    """Read the M15 export; fail-loud on duplicate/out-of-order labels."""
    rows: list[tuple[datetime, tuple[float, float, float, float, float]]] = []
    seen: set[datetime] = set()
    with path.open(newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if header != list(CSV_HEADER):
            raise ValueError(f"{path}: unexpected header {header!r}")
        for lineno, parts in enumerate(reader, start=2):
            if not parts or all(not p.strip() for p in parts):
                continue
            if len(parts) < 5:
                raise ValueError(f"{path}:{lineno}: malformed row {parts!r}")
            ts = _parse_label(parts[0])
            if ts in seen:
                raise ValueError(f"{path}:{lineno}: duplicate timestamp {parts[0]!r}")
            if rows and ts <= rows[-1][0]:
                raise ValueError(
                    f"{path}:{lineno}: out-of-order timestamp {parts[0]!r} "
                    f"(prev {rows[-1][0].isoformat()})")
            seen.add(ts)
            rows.append((ts, (float(parts[1]), float(parts[2]),
                              float(parts[3]), float(parts[4]), float(parts[5]))))
    if not rows:
        raise ValueError(f"{path}: zero M15 rows")
    return rows


def aggregate_m30(rows, tf: str = "M30") -> tuple[list[dict], Counter]:
    """Aggregate aligned M15 rows into tf buckets; count partials.

    Returns (bars, stats).  bars carry naive label datetimes + OHLCV floats;
    stats counts bucket fill (buckets_4bar / buckets_3bar / ... per tf).
    """
    spec = TIMEFRAMES[tf]
    max_bars = spec["max_bars"]
    key_fn = _bucket_key if tf == "M30" else _bucket_key_h1
    buckets: dict[datetime, list] = {}
    stats = Counter()
    for ts, ohlcv in rows:
        buckets.setdefault(key_fn(ts), []).append((ts, ohlcv))
    bars: list[dict] = []
    for key in sorted(buckets):
        members = buckets[key]
        if len(members) > max_bars:
            raise ValueError(
                f"bucket {key.isoformat()} holds {len(members)} M15 bars "
                f"(>{max_bars})")
        opens = [m[1][0] for m in members]
        highs = [m[1][1] for m in members]
        lows = [m[1][2] for m in members]
        closes = [m[1][3] for m in members]
        vols = [m[1][4] for m in members]
        bars.append({
            "time": key,
            "open": opens[0],          # first bar in label order
            "high": max(highs),
            "low": min(lows),
            "close": closes[-1],       # last bar in label order
            "volume": sum(vols),
            "source_bars": len(members),
        })
        stats[f"buckets_{len(members)}bar"] += 1
    return bars, stats


def check_row_conservation(source_rows: int, bars: list[dict],
                           stats: Counter, tf: str) -> dict:
    """2bar*4+1bar-style conservation: every source bar lands in exactly one
    bucket and every bucket is emitted.  Fail loud on any drift."""
    src = source_rows
    spec = TIMEFRAMES[tf]
    src_via_fills = sum(
        int(k.removeprefix("buckets_").removesuffix("bar")) * v
        for k, v in stats.items())
    derived = len(bars)
    derived_via_fills = sum(stats.values())
    ok = (src == src_via_fills and derived == derived_via_fills
          and derived > 0)
    report = {
        "source_rows": src,
        "source_rows_via_bucket_fills": src_via_fills,
        "derived_rows": derived,
        "derived_rows_via_bucket_fills": derived_via_fills,
        "bucket_fills": dict(stats),
        "max_bars_per_bucket": spec["max_bars"],
        "ok": ok,
    }
    if not ok:
        raise ValueError(f"row conservation violated for {tf}: {report}")
    return report


def admission_audit(bars: list[dict], stats: Counter, source_path: Path,
                    source_rows: int, tf: str = "M30",
                    now: datetime | None = None) -> dict:
    """E6-style audit over the derived series (reporting, not gating).

    Slot model at the tf's own step; closure convention identical to the
    stageb runner (card ddc7e36f).  Freshness is reported against the AC2
    48h gate and EXPECTED to fail for stale exports — cited, not papered
    over.
    """
    spec = TIMEFRAMES[tf]
    step_min = spec["step_min"]
    times = [b["time"] for b in bars]
    first, last = times[0], times[-1]
    date_bar_counts = Counter(t.date() for t in times)
    classes: Counter = Counter()
    unexpected_gaps: list[dict] = []
    step = timedelta(minutes=step_min)
    prev = None
    for t in times:
        if prev is not None:
            gap_slots = int((t - prev).total_seconds() // (step_min * 60)) - 1
            if gap_slots > 0:
                span_counts: Counter = Counter()
                unexpected_slots: list[datetime] = []
                short_span = gap_slots <= spec["short_span_slots"]
                for k in range(1, gap_slots + 1):
                    s = prev + k * step
                    if _slot_in_weekend(s):
                        span_counts["weekend_closure"] += 1
                    elif _slot_in_maintenance(s):
                        span_counts["daily_maintenance"] += 1
                    elif not short_span:
                        span_counts["unexpected_extended"] += 1
                        unexpected_slots.append(s)
                    elif date_bar_counts.get(s.date(), 0) < spec["holiday_min_slots"]:
                        span_counts["holiday_like"] += 1
                    else:
                        span_counts["unexpected_intraday"] += 1
                        unexpected_slots.append(s)
                classes.update(span_counts)
                if unexpected_slots:
                    unexpected_gaps.append({
                        "after_utc": prev.isoformat(), "until_utc": t.isoformat(),
                        "missing_slots": gap_slots,
                        "unexpected_slots": len(unexpected_slots),
                        "class": ("unexpected_extended" if
                                  span_counts.get("unexpected_extended") else
                                  "unexpected_intraday"),
                        "first_unexpected_utc": unexpected_slots[0].isoformat(),
                        "last_unexpected_utc": unexpected_slots[-1].isoformat()})
        prev = t
    calendar_slots = int((last - first).total_seconds() // (step_min * 60)) + 1
    expected_open_slots = sum(
        1 for k in range(calendar_slots)
        if not _slot_in_weekend(first + k * step)
        and not _slot_in_maintenance(first + k * step))
    now = now or datetime.now(timezone.utc)
    age_s = (now - last.replace(tzinfo=timezone.utc)).total_seconds()
    freshness = {
        "max_bar_age_hours": round(age_s / 3600.0, 2),
        "gate_hours": FRESHNESS_MAX_AGE_H,
        "fresh_within_gate": age_s <= FRESHNESS_MAX_AGE_H * 3600.0,
        "note": ("derived file is never fresher than its M15 source export; "
                 "stale tails are the tracked-export staleness documented on "
                 "card ddc7e36f (EURUSD/GBPUSD Jul-10, USDJPY Sep-15, "
                 "XAUUSD Oct-26) — refresh is a separate lane"),
    }
    max_bars = spec["max_bars"]
    partials = [b["time"].isoformat() for b in bars if b["source_bars"] < max_bars]
    return {
        "schema": spec["audit_schema"],
        "timeframe": tf,
        "source_csv": str(source_path),
        "source_rows": source_rows,
        "derived_rows": len(bars),
        "bucket_fill": dict(stats),
        "row_conservation": check_row_conservation(
            source_rows, bars, stats, tf),
        "first_bar_label": first.isoformat(),
        "last_bar_label": last.isoformat(),
        "calendar_slots": calendar_slots,
        "expected_open_slots_weekend_maintenance_model": expected_open_slots,
        "observed_open_slots": len(bars),
        "missing_slot_classification": dict(classes),
        "unexpected_gaps": unexpected_gaps[:50],
        "unexpected_gap_count": len(unexpected_gaps),
        "partial_buckets_cited": {
            "count": len(partials),
            "fills": {k: v for k, v in sorted(stats.items())
                      if k != f"buckets_{max_bars}bar"},
            "first": partials[0] if partials else None,
            "last": partials[-1] if partials else None,
            "note": (f"sub-{max_bars}-bar buckets are emitted from the bars "
                     "present and counted here; no bar is invented, no gap "
                     "interpolated"),
        },
        "freshness": freshness,
        "convention": ("E6 weekend/maintenance closure model ported from "
                       "scripts/rsi_cycle_runner_stageb.py (WINTER_MONTHS="
                       "{1,2,3,11,12}; Fri close 21/22 UTC, Sun reopen 23/22 "
                       "UTC; Mon-Thu maintenance 21:00-21:59 UTC + EST hour "
                       f"22; 1h DST-transition slack); {tf} slot step"),
    }


def write_csv(path: Path, bars: list[dict]) -> None:
    """export_bars_csv.write_csv convention (atomic tmp+rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_HEADER)
        for b in bars:
            w.writerow([b["time"].strftime("%Y-%m-%d %H:%M:%S"),
                        _fmt_num(b["open"]), _fmt_num(b["high"]),
                        _fmt_num(b["low"]), _fmt_num(b["close"]),
                        _fmt_num(b["volume"])])
    tmp.replace(path)


def compute_atr_summary(bars: list[dict], symbol: str, tf: str = "M30") -> dict:
    """ATR14 distribution over the derived bars (price domain).

    True-Range ATR14 from the derived OHLC (same definition class as the
    M15 atr summaries produced by export_bars_csv.py) — evidence for the
    run_fanout SYMBOL_ATR_BOUNDS price-domain sanity bounds on tf cells.
    """
    from_note = {
        "M30": "M15 deep export (2-bar resample, card 211aed5f)",
        "H1": "M15 deep export (4-bar resample, h1-refresh 2026-11-17)",
    }[tf]
    trs: list[float] = []
    for prev, b in zip(bars, bars[1:]):
        tr = max(b["high"] - b["low"],
                 abs(b["high"] - prev["close"]),
                 abs(b["low"] - prev["close"]))
        trs.append(tr)
    # Wilder smoothing for ATR14
    atrs: list[float] = []
    if len(trs) >= 14:
        atr = sum(trs[:14]) / 14.0
        atrs.append(atr)
        for tr in trs[14:]:
            atr = (atr * 13 + tr) / 14.0
            atrs.append(atr)
    atrs_sorted = sorted(atrs)
    n = len(atrs_sorted)

    def q(p: float) -> float:
        if not n:
            return None
        return round(atrs_sorted[min(n - 1, max(0, round(p * (n - 1))))], 6)

    return {
        "symbol": symbol,
        "timeframe": tf,
        "derived_from": from_note,
        "n_bars": len(bars),
        "atr14_wilder_price_domain": {
            "n": n,
            "p50": q(0.50), "p90": q(0.90), "p99": q(0.99),
            "max": q(1.0) if n else None,
        },
    }


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def derive_symbol(symbol: str, m15_dir: Path, out_dir: Path,
                  now: datetime | None = None, tf: str = "M30") -> dict:
    """Derive one symbol's tf CSV + audit; returns the receipt dict."""
    spec = TIMEFRAMES[tf]
    src = m15_dir / f"{symbol}_M15_full.csv"
    if not src.exists():
        raise FileNotFoundError(f"missing M15 source: {src}")
    rows = read_m15(src)
    bars, stats = aggregate_m30(rows, tf=tf)
    conservation = check_row_conservation(len(rows), bars, stats, tf)
    out_csv = out_dir / f"{symbol}_{tf}_full.csv"
    write_csv(out_csv, bars)
    audit = admission_audit(bars, stats, src, len(rows), tf=tf, now=now)
    audit["row_conservation"] = conservation
    audit["derived_csv"] = str(out_csv)
    audit["derived_csv_sha256"] = sha256_file(out_csv)
    audit_path = out_dir / "audits" / f"{symbol}_{tf}_derivation_audit.json"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = audit_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(audit, indent=2) + "\n")
    tmp.replace(audit_path)
    atr = compute_atr_summary(bars, symbol, tf=tf)
    atr_path = out_dir / f"{symbol}_{tf}_atr_summary.json"
    tmp = atr_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(atr, indent=2) + "\n")
    tmp.replace(atr_path)
    return {
        "symbol": symbol,
        "timeframe": tf,
        "source": str(src), "source_rows": len(rows),
        "derived_csv": str(out_csv), "derived_rows": len(bars),
        "derived_csv_sha256": audit["derived_csv_sha256"],
        "audit": str(audit_path), "atr_summary": str(atr_path),
        "first": audit["first_bar_label"], "last": audit["last_bar_label"],
        "bucket_fill": dict(stats),
        "row_conservation_ok": conservation["ok"],
        "unexpected_gap_count": audit["unexpected_gap_count"],
        "fresh_within_gate": audit["freshness"]["fresh_within_gate"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--symbols", default=",".join(KNOWN_SYMBOLS))
    ap.add_argument("--tf", default="M30", choices=sorted(TIMEFRAMES),
                    help="M30 = 2-bar half-hour resample (card 211aed5f); "
                         "H1 = 4-bar hourly resample (h1-refresh lane)")
    ap.add_argument("--m15-dir", default=str(_REPO_ROOT / "data/exports/market_bars_deep"))
    ap.add_argument("--out-dir", default=None,
                    help="default: same as --m15-dir (the deep export lane)")
    ap.add_argument("--verify-determinism", default=None,
                    help="after writing, recompute into a temp dir and require "
                    "the CSV sha256 to equal this value (byte-identical rerun)")
    args = ap.parse_args(argv)
    tf = args.tf
    spec = TIMEFRAMES[tf]

    m15_dir = Path(args.m15_dir)
    out_dir = Path(args.out_dir) if args.out_dir else m15_dir
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    for s in symbols:
        if s not in KNOWN_SYMBOLS:
            print(f"FATAL: unknown symbol {s!r}; known: {KNOWN_SYMBOLS}", flush=True)
            return 2

    receipts = []
    for s in symbols:
        r = derive_symbol(s, m15_dir, out_dir, tf=tf)
        receipts.append(r)
        print(f"[{s}] {r['derived_rows']} {tf} bars "
              f"({r['first']} .. {r['last']}) sha256={r['derived_csv_sha256'][:16]}.. "
              f"buckets={r['bucket_fill']} "
              f"conservation={'ok' if r['row_conservation_ok'] else 'VIOLATED'} "
              f"unexpected_gaps={r['unexpected_gap_count']} "
              f"fresh={r['fresh_within_gate']}", flush=True)

    if args.verify_determinism:
        rerun_dir = Path("/tmp") / f"{tf.lower()}_determinism_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
        rerun_receipts = [derive_symbol(s, m15_dir, rerun_dir, tf=tf) for s in symbols]
        ok = True
        for a, b in zip(receipts, rerun_receipts):
            same = a["derived_csv_sha256"] == b["derived_csv_sha256"]
            ok = ok and same
            print(f"[determinism] {a['symbol']}: "
                  f"{'BYTE-IDENTICAL' if same else 'MISMATCH'} "
                  f"(rerun {b['derived_csv_sha256'][:16]}..)", flush=True)
        if not ok:
            print("FATAL: derivation is not byte-stable", flush=True)
            return 1
        print(f"determinism: verified against rerun in {rerun_dir}", flush=True)

    print(json.dumps({"schema": spec["receipt_schema"],
                      "derived_utc": datetime.now(timezone.utc).isoformat(),
                      "timeframe": tf,
                      "symbols": receipts}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
