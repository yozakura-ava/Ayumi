#!/usr/bin/env python3
"""Export per-symbol bar history CSVs + ONE-table spread stats (card 929ae3b9).

Reads the gateway market duckdb (``bars`` table: symbol, timeframe,
timestamp_utc, open, high, low, close, volume, spread_pips) and writes, per
requested (symbol, TF):

- ``<out-dir>/<SYMBOL>_<TF>_full.csv`` — the exact file convention the
  factory consumes (``Date,Open,High,Low,Close,Volume`` header, space
  separated ``%Y-%m-%d %H:%M:%S`` timestamps in UTC wall-clock, ordered by
  timestamp).  This matches the existing ``XAUUSD_*_full.csv`` exports
  (verified 2026-11-02: the XAUUSD CSV's labeled 02:00 row matches the
  duckdb 02:00 UTC epoch, not 06:00 UTC — labels are UTC wall time).
- ``data/spreads/<symbol>_spread_stats.json`` — the ONE-table spread stats
  file (schema "1", same shape as ``xauusd_spread_stats.json``) computed
  from the broker-recorded ``spread_pips`` column over the full exported
  history.  Provisional-bootstrap convention: live sampler files replace
  these after >=1 week of samples, schema-identically.
- ``<out-dir>/<SYMBOL>_<TF>_atr_summary.json`` — ATR14 distribution
  (evidence for ``run_fanout.SYMBOL_ATR_BOUNDS`` price-domain sanity
  bounds).

Fail-loud: duplicate normalized timestamps, missing table, or a (symbol,
TF) cell below ``ADMISSION_MIN_BARS`` (printed loudly; the fanout freeze
re-checks admission at run time regardless).

Usage (repo root; run where the duckdb lives — gateway):
    PYTHONPATH=src python3 scripts/factory/export_bars_csv.py \
        --symbol GBPUSD --timeframes M15

Extend mode (card c43c23e4 — NO duckdb access, single-writer invariant
preserved): add missing wave-TF rows to an existing ONE-table spread stats
file, derived from the same symbol's measured M15 distribution and flagged
``cost_modeled`` (the wave path KeyError'd 'M5' on FX tables exported
M15-only):
    PYTHONPATH=src python3 scripts/factory/export_bars_csv.py \
        --extend-stats data/spreads/eurusd_spread_stats.json --timeframes M5,H1
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import statistics
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
# Same shim order as run_fanout.py: src/forex_bot first (the `backtest`
# package lives there), then src (the `forex_bot` package itself).
for _p in (str(_REPO_ROOT / "src" / "forex_bot"), str(_REPO_ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import run_fanout as _rf  # noqa: E402  (single source of truth: pip_size_for)

from forex_bot.factory.templates.catalog import ADMISSION_MIN_BARS  # noqa: E402

DEFAULT_DB = _REPO_ROOT / "data" / "ayumi_market.duckdb"
DEFAULT_OUT_DIR = _REPO_ROOT / "data" / "exports" / "market_bars_deep"
DEFAULT_STATS_DIR = _REPO_ROOT / "data" / "spreads"

CSV_HEADER = ("Date", "Open", "High", "Low", "Close", "Volume")

SPREAD_STATS_SCHEMA = "1"


def _norm_ts(raw: int) -> int:
    """Normalize epoch to seconds; broker ms rows (GBPUSD M1/M30) defused."""
    return raw // 1000 if raw > 10_000_000_000 else raw


def fetch_bars(con, symbol: str, tf: str) -> tuple[list[dict], dict]:
    rows = con.execute(
        """
        SELECT timestamp_utc, open, high, low, close, volume, spread_pips
        FROM bars WHERE symbol = ? AND timeframe = ?
        ORDER BY timestamp_utc
        """,
        [symbol, tf],
    ).fetchall()
    bars: list[dict] = []
    seen: set[int] = set()
    dups = 0
    ms_rows = 0
    for raw_ts, o, h, low, c, vol, spread in rows:
        ts = _norm_ts(int(raw_ts))
        if int(raw_ts) > 10_000_000_000:
            ms_rows += 1
        if ts in seen:
            dups += 1
            continue
        seen.add(ts)
        bars.append({
            "ts": ts, "open": float(o), "high": float(h), "low": float(low),
            "close": float(c), "volume": float(vol or 0),
            "spread_pips": (None if spread is None else float(spread)),
        })
    info = {"rows": len(rows), "unique": len(bars), "duplicates_dropped": dups,
            "ms_epoch_rows_normalized": ms_rows}
    return bars, info


def write_csv(path: Path, bars: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_HEADER)
        for b in bars:
            stamp = dt.datetime.fromtimestamp(b["ts"], dt.timezone.utc)
            w.writerow([stamp.strftime("%Y-%m-%d %H:%M:%S"),
                        f'{b["open"]:g}', f'{b["high"]:g}', f'{b["low"]:g}',
                        f'{b["close"]:g}', f'{b["volume"]:g}'])
    tmp.replace(path)  # atomic — a half-written CSV must never be loadable


def spread_stats_block(bars: list[dict], pip_size: float) -> dict:
    """ONE-table spread stats in PIPS.

    The duckdb ``spread_pips`` column stores PRICE-domain spread (verified
    2026-11-02: GBPUSD p90 0.000136 = 1.36 pips at pip 0.0001; XAUUSD rows
    are 0.0 in this DB).  The stats-file convention is true pips (see
    xauusd_spread_samples.jsonl: spread_pips = spread_price / pip_size),
    so convert by the symbol's pip size — feeding price-domain values as
    pips would understate FX costs ~10000x (the wave-3 domain-mismatch
    class again, on the input side).
    """
    vals = sorted(
        (b["spread_pips"] / pip_size)
        for b in bars if b["spread_pips"] is not None
    )
    n = len(vals)
    if not n:
        return {"n": 0, "spread_pips": {}}

    def q(p: float) -> float:
        idx = min(n - 1, max(0, round(p * (n - 1))))
        return round(vals[idx], 4)

    return {
        "n": n,
        "spread_pips": {
            "p50": q(0.50), "p90": q(0.90), "p99": q(0.99),
            "max": round(vals[-1], 4), "mean": round(statistics.fmean(vals), 4),
        },
    }


def write_spread_stats(path: Path, symbol: str, per_tf: dict[str, list[dict]],
                       pip_size: float) -> None:
    stamps = [b["ts"] for bars in per_tf.values() for b in bars]
    doc = {
        "schema": SPREAD_STATS_SCHEMA,
        "symbol": symbol,
        "generated_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "n_samples": len(stamps),
        "n_no_quote": 0,
        "collection_window_utc": {
            "first": dt.datetime.fromtimestamp(min(stamps), dt.timezone.utc).isoformat(),
            "last": dt.datetime.fromtimestamp(max(stamps), dt.timezone.utc).isoformat(),
        },
        "per_timeframe": {tf: spread_stats_block(bars, pip_size) for tf, bars in sorted(per_tf.items())},
        "spread_units": "pips (converted from duckdb price-domain spread by pip_size)",
        "pip_size": pip_size,
        "note": (
            "ONE source-of-truth spread table for SpreadGate thresholds + cost "
            f"model, bootstrap-derived from the duckdb bars spread_pips column "
            f"(full exported history) for {symbol} — card 929ae3b9. Provisional "
            "until a live sampler collects >=1 week of samples; replace "
            "schema-identically (same convention as xauusd_spread_stats.json)."
        ),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    tmp.replace(path)


def atr14_series(bars: list[dict]) -> list[float]:
    """ATR14 exactly as the factory runner computes it (trailing mean of TR).

    Mirrors ``run_fanout.atr14``: the ATR value at bar ``i`` averages the
    true ranges of bars ``[i-14, i)`` (the bar itself excluded).
    """
    out: list[float] = []
    n = len(bars)
    for i in range(n):
        lo = max(0, i - 14)
        trs = []
        for j in range(lo, i):
            pc = bars[j - 1]["close"] if j > 0 else bars[j]["open"]
            trs.append(max(bars[j]["high"] - bars[j]["low"],
                           abs(bars[j]["high"] - pc), abs(bars[j]["low"] - pc)))
        out.append(sum(trs) / len(trs) if trs else 0.0)
    return out


def write_atr_summary(path: Path, symbol: str, tf: str, bars: list[dict]) -> dict:
    series = atr14_series(bars)[14:]  # drop warmup zeros
    s = sorted(series)
    n = len(s)
    if n == 0:
        doc = {"symbol": symbol, "timeframe": tf, "n_bars": len(bars), "n_atr": 0,
               "atr14": {}, "note": "insufficient bars beyond the 14-bar warmup"}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc, indent=2) + "\n")
        return doc

    def q(p: float) -> float:
        return round(s[min(n - 1, max(0, round(p * (n - 1))))], 6)

    doc = {
        "symbol": symbol, "timeframe": tf, "n_bars": len(bars), "n_atr": n,
        "atr14": {"min": q(0.0), "p01": q(0.01), "p50": q(0.50), "p99": q(0.99), "max": q(1.0)},
        "purpose": "evidence for run_fanout.SYMBOL_ATR_BOUNDS price-domain sanity bounds (card 929ae3b9)",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + "\n")
    return doc


# Wave TFs the per-symbol ONE-table spread stats must cover (card c43c23e4).
# XAUUSD's table already carries M1/M5/M15/M30/H1 measured; the FX tables
# were exported M15-only (the export default ``--timeframes M15``) and the
# wave path KeyError'd 'M5' (run_fanout.spread_for_tf indexes
# per_timeframe[tf] directly).
WAVE_SPREAD_TFS = ("M15", "M30", "H1", "M5")  # M30 added: card 211aed5f (derived M30 lane needs a spread row or run_fanout.spread_for_tf KeyErrors)
# Measured donor distribution for derived rows: spread is a market-state
# property sampled per bar (roughly TF-independent), so a missing TF row
# copies the same symbol's measured M15 distribution — conservative (never
# understates vs the donor p90) and flagged cost_modeled, n=0 (no direct
# samples claimed).
DERIVED_TF_DONOR = "M15"


def write_json_atomic(path: Path, doc: dict) -> None:
    """Atomic JSON write (tmp + rename) — a half-written table must never load."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    tmp.replace(path)  # atomic — same convention as write_csv


def derive_missing_tf_rows(stats_doc: dict, tfs: list[str]) -> list[str]:
    """Add wave-TF rows missing from a per-symbol ONE-table, in place.

    card c43c23e4 edge case: a wave TF missing from a symbol's table raised
    KeyError in ``run_fanout.spread_for_tf``.  The repair ADDS the missing
    rows rather than widening any code fallback.  Measured rows are never
    modified.  Returns the list of added TFs.
    """
    per_tf = stats_doc.get("per_timeframe")
    if not isinstance(per_tf, dict) or not per_tf:
        raise ValueError(
            f"stats table has no per_timeframe rows: {stats_doc.get('symbol')!r}"
        )
    donor = per_tf.get(DERIVED_TF_DONOR)
    if not donor or not donor.get("spread_pips"):
        raise ValueError(
            f"cannot derive: donor row {DERIVED_TF_DONOR!r} missing/empty in "
            f"{stats_doc.get('symbol')!r} table — export measured stats first"
        )
    added: list[str] = []
    for tf in tfs:
        if tf in per_tf:
            continue
        per_tf[tf] = {
            "n": 0,
            "spread_pips": dict(donor["spread_pips"]),
            "cost_modeled": True,
            "derived_from": (
                f"{DERIVED_TF_DONOR} measured distribution (card c43c23e4; "
                "conservative: never understates vs donor p90)"
            ),
            "derived_utc": dt.datetime.now(dt.timezone.utc).isoformat(
                timespec="seconds"
            ),
        }
        added.append(tf)
    if added:
        flags = stats_doc.setdefault("cost_modeled_tfs", [])
        for tf in added:
            if tf not in flags:
                flags.append(tf)
        stats_doc["note"] = stats_doc.get("note", "") + (
            f" card c43c23e4: TFs {','.join(added)} added as cost_modeled rows "
            f"derived from the measured {DERIVED_TF_DONOR} distribution (no "
            "direct spread samples at those TFs in the analytics store yet)."
        )
    return added


def extend_stats_mode(args: argparse.Namespace) -> int:
    """``--extend-stats PATH [--timeframes ...]`` — never opens duckdb."""
    path: Path = args.extend_stats
    if not path.exists():
        print(f"FATAL: stats table not found: {path}", file=sys.stderr)
        return 2
    tfs = [t.strip().upper() for t in args.timeframes.split(",") if t.strip()]
    if not tfs:
        tfs = list(WAVE_SPREAD_TFS)
    doc = json.loads(path.read_text())
    added = derive_missing_tf_rows(doc, tfs)
    if not added:
        print(f"{path.name}: requested TFs {','.join(tfs)} all present — no changes")
        return 0
    write_json_atomic(path, doc)
    print(
        f"{path.name}: added cost_modeled rows for {','.join(added)} "
        f"(donor {DERIVED_TF_DONOR} measured distribution; duckdb untouched)"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--symbol", default=None, help="e.g. GBPUSD (uppercase); required for export mode")
    ap.add_argument(
        "--extend-stats",
        type=Path,
        default=None,
        help="extend an existing ONE-table spread stats file with missing wave-TF rows (card c43c23e4); no duckdb access",
    )
    ap.add_argument("--timeframes", default="M15", help="comma-separated, e.g. M15,M5,H1")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--stats-dir", type=Path, default=DEFAULT_STATS_DIR)
    ap.add_argument("--no-spread-stats", action="store_true")
    args = ap.parse_args(argv)

    if args.extend_stats is not None:
        # Extend mode NEVER opens duckdb — the live engine holds the write
        # lock and no competing connection may be opened (card c43c23e4).
        return extend_stats_mode(args)

    import duckdb

    if not args.symbol:
        print("FATAL: --symbol is required for export mode", file=sys.stderr)
        return 2
    symbol = args.symbol.strip().upper()
    if not symbol.isalnum():
        print(f"FATAL: bad symbol {args.symbol!r}", file=sys.stderr)
        return 2
    tfs = [t.strip().upper() for t in args.timeframes.split(",") if t.strip()]
    if not args.db.exists():
        print(f"FATAL: duckdb not found: {args.db} (export runs where the DB lives)", file=sys.stderr)
        return 2

    con = duckdb.connect(str(args.db), read_only=True)
    try:
        pip_size = _rf.pip_size_for(symbol)  # fail-loud unknown symbol
    except SystemExit:
        return 2
    rc = 0
    per_tf_bars: dict[str, list[dict]] = {}
    for tf in tfs:
        bars, info = fetch_bars(con, symbol, tf)
        if info["duplicates_dropped"]:
            print(f"{symbol} {tf}: dropped {info['duplicates_dropped']} duplicate-timestamp rows")
        if info["ms_epoch_rows_normalized"]:
            print(f"{symbol} {tf}: normalized {info['ms_epoch_rows_normalized']} ms-epoch rows")
        if not bars:
            print(f"FATAL: no bars for {symbol} {tf} in {args.db}", file=sys.stderr)
            return 2
        per_tf_bars[tf] = bars
        csv_path = args.out_dir / f"{symbol}_{tf}_full.csv"
        write_csv(csv_path, bars)
        floor = ADMISSION_MIN_BARS.get(tf)
        verdict = "PASS" if floor is None or len(bars) >= floor else "BELOW-ADMISSION"
        if verdict != "PASS":
            rc = 3
        print(f"{symbol} {tf}: wrote {csv_path} ({len(bars)} bars; "
              f"admission floor {floor}: {verdict}; "
              f"{dt.datetime.fromtimestamp(bars[0]['ts'], dt.timezone.utc):%Y-%m-%d} -> "
              f"{dt.datetime.fromtimestamp(bars[-1]['ts'], dt.timezone.utc):%Y-%m-%d})")
        atr_path = args.out_dir / f"{symbol}_{tf}_atr_summary.json"
        atr = write_atr_summary(atr_path, symbol, tf, bars)
        a = atr.get("atr14") or {}
        if a:
            print(f"{symbol} {tf}: ATR14 min/p01/p50/p99/max = "
                  f"{a['min']}/{a['p01']}/{a['p50']}/{a['p99']}/{a['max']} -> {atr_path}")
        else:
            print(f"{symbol} {tf}: ATR14 summary skipped (insufficient bars) -> {atr_path}")

    if not args.no_spread_stats:
        stats_path = args.stats_dir / f"{symbol.lower()}_spread_stats.json"
        write_spread_stats(stats_path, symbol, per_tf_bars, pip_size)
        print(f"spread stats (pips, pip_size={pip_size:g}) -> {stats_path}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
