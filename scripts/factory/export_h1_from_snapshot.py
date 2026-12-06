#!/usr/bin/env python3
"""Export H1 deep-lane CSVs for the FX majors from a pinned DuckDB snapshot
(card 211aed5f; ddc7e36f snapshot pattern).

The live writer (storage.market_duckdb_writer, 15/30/60-minute timeframes)
holds H1 bars only since mid-June 2026 — the majors' H1 depth is ~2.6k bars,
far below the 8,000-bar H1 admission floor.  This script therefore:

1. snapshots the live DB exactly like the stageb runner (db+wal copied
   TOGETHER, torn-guard, WAL replay + CHECKPOINT, sha256 pin — the live
   database is NEVER opened through duckdb and the engine soak is untouched);
2. exports per-symbol ``{SYM}_H1_full.csv`` in the exact export_bars_csv
   file convention (``Date,Open,High,Low,Close,Volume``, ``%Y-%m-%d
   %H:%M:%S`` UTC wall labels, ``%g`` floats, atomic tmp+rename);
3. writes a per-symbol audit JSON under ``audits/`` recording the snapshot
   provenance (sha256, taken_at, torn-guard result), the covered window,
   row/defusal counts, and an HONEST admission verdict against the floor —
   today's exports are expected to be admission-FAILING; they establish the
   file lane and state the true depth, with no overstated claims.  Wave-3+
   re-exports when depth allows;
4. documents XAUUSD H1 scoreability from the tracked 15,003-bar export
   (scoreable-but-thin verdict with the walk-forward geometry spelled out).

Usage (repo root, engine venv — needs duckdb 2.0.0 for storage v999):
    PYTHONPATH=src .venv/bin/python scripts/factory/export_h1_from_snapshot.py \
        --symbols EURUSD,GBPUSD,USDJPY
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT / "src"),
           str(_REPO_ROOT / "src" / "forex_bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from rsi_cycle_runner_stageb import snapshot_market_db  # noqa: E402 (verbatim ddc7e36f pattern)

CSV_HEADER = ("Date", "Open", "High", "Low", "Close", "Volume")

#: H1 admission floor — canonical source catalog.ADMISSION_MIN_BARS["H1"].
#: Imported lazily in main() so --help works without the engine venv.
H1_FLOOR_FALLBACK = 8_000

#: run_fanout walk-forward geometry (card 323564c1 constants) for the
#: scoreability math.
WF_WINDOWS = 5
TRAIN_RATIO = 0.7
VAL_RATIO = 0.15
HOLDOUT_FRAC = 0.2


def _norm_ts(raw: int) -> int:
    """export_bars_csv._norm_ts convention: broker ms rows defused."""
    return raw // 1000 if raw > 10_000_000_000 else raw


def write_csv(path: Path, bars: list[dict]) -> None:
    """export_bars_csv.write_csv convention (atomic tmp+rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_HEADER)
        for b in bars:
            stamp = datetime.fromtimestamp(b["ts"], timezone.utc)
            w.writerow([stamp.strftime("%Y-%m-%d %H:%M:%S"),
                        f'{b["open"]:g}', f'{b["high"]:g}', f'{b["low"]:g}',
                        f'{b["close"]:g}', f'{b["volume"]:g}'])
    tmp.replace(path)


def fetch_h1(con, symbol: str) -> tuple[list[dict], dict]:
    """Ordered H1 rows off the SNAPSHOT (read-only); dup/ms defused."""
    rows = con.execute(
        "SELECT timestamp_utc, open, high, low, close, volume FROM bars "
        "WHERE symbol = ? AND timeframe = 'H1' ORDER BY timestamp_utc",
        [symbol]).fetchall()
    bars: list[dict] = []
    seen: set[int] = set()
    dups = ms_rows = 0
    for raw_ts, o, h, low, c, vol in rows:
        ts = _norm_ts(int(raw_ts))
        if int(raw_ts) > 10_000_000_000:
            ms_rows += 1
        if ts in seen:
            dups += 1
            continue
        seen.add(ts)
        bars.append({"ts": ts, "open": float(o), "high": float(h),
                     "low": float(low), "close": float(c),
                     "volume": float(vol or 0)})
    info = {"rows": len(rows), "unique": len(bars),
            "duplicates_dropped": dups, "ms_epoch_rows_normalized": ms_rows}
    return bars, info


def scoreability(n_bars: int, floor: int) -> dict:
    """Honest H1 scoreability verdict under the fanout WF geometry.

    run_fanout freezes holdout = last HOLDOUT_FRAC of bars; WalkForwardValidator
    slices the remaining wf_bars into WF_WINDOWS windows of wf_bars/WF_WINDOWS
    each (train 0.7 / val 0.15 / test 0.15 of the window).  The verdict states
    the formal gate result AND the per-window depth so nobody mistakes a
    pass for statistical comfort.
    """
    holdout_bars = int(n_bars * HOLDOUT_FRAC)
    wf_bars = n_bars - holdout_bars
    window_bars = wf_bars // WF_WINDOWS if wf_bars >= WF_WINDOWS else 0
    test_bars = int(window_bars * (1.0 - TRAIN_RATIO - VAL_RATIO))
    admission_pass = n_bars >= floor
    if not admission_pass:
        verdict = ("below_floor_not_scoreable: admission gate fails; "
                   "run_fanout marks these cells skipped_admission")
    elif window_bars < 3000:
        verdict = ("scoreable_but_thin: passes the floor but per-window depth "
                   "is a small fraction of the M15 lane's — expect wide "
                   "per-window confidence intervals; treat go/no-go as advisory")
    else:
        verdict = "scoreable: floor passed with usable per-window depth"
    return {
        "n_bars": n_bars, "admission_floor_h1": floor,
        "admission_pass": admission_pass,
        "holdout_frac": HOLDOUT_FRAC, "holdout_bars": holdout_bars,
        "wf_bars": wf_bars, "wf_windows": WF_WINDOWS,
        "window_bars": window_bars, "test_bars_per_window": test_bars,
        "verdict": verdict,
    }


def sha256_file(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def export_symbol(con, symbol: str, out_dir: Path, floor: int,
                  provenance: dict, force: bool) -> dict:
    out_csv = out_dir / f"{symbol}_H1_full.csv"
    if out_csv.exists() and not force:
        raise FileExistsError(
            f"{out_csv} exists (tracked lane refuses silent clobber); "
            "pass --force to regenerate")
    bars, info = fetch_h1(con, symbol)
    if not bars:
        raise ValueError(f"snapshot holds zero H1 bars for {symbol}")
    write_csv(out_csv, bars)
    first = datetime.fromtimestamp(bars[0]["ts"], timezone.utc).isoformat()
    last = datetime.fromtimestamp(bars[-1]["ts"], timezone.utc).isoformat()
    audit = {
        "schema": "h1_snapshot_export_audit_v1",
        "card": "211aed5f-0065-451f-8130-7ab68e6a65be",
        "symbol": symbol, "timeframe": "H1",
        "exported_csv": str(out_csv),
        "exported_csv_sha256": sha256_file(out_csv),
        "rows": info,
        "covered_window_utc": {"first": first, "last": last},
        "depth_note": ("the live writer holds H1 history only from mid-June "
                       "2026; this file covers exactly the snapshot's H1 span "
                       "and makes NO claim on deeper history (the deep M15/M5 "
                       "exports end Jul-10/Sep-15/Oct-26 per card ddc7e36f "
                       "staleness) — re-export when live depth allows"),
        "scoreability": scoreability(len(bars), floor),
        "snapshot_provenance": provenance,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
    }
    audit_path = out_dir / "audits" / f"{symbol}_H1_export_audit.json"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = audit_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(audit, indent=2) + "\n")
    tmp.replace(audit_path)
    return audit


def xauusd_scoreability_doc(deep_dir: Path, floor: int) -> dict:
    """Scoreability of the TRACKED XAUUSD H1 export (frozen, 15,003 bars).

    The snapshot's XAUUSD H1 (~2.5k) is fresher but thinner; the tracked
    export is the deep lane.  Both numbers are documented; the verdict uses
    the tracked export (the file the factory actually reads).
    """
    path = deep_dir / "XAUUSD_H1_full.csv"
    with path.open(newline="") as fh:
        rows = list(csv.reader(fh))
    n = len(rows) - 1
    doc = {
        "schema": "xauusd_h1_scoreability_v1",
        "card": "211aed5f-0065-451f-8130-7ab68e6a65be",
        "tracked_export": str(path), "n_bars": n,
        "covered_window_utc": {"first": rows[1][0], "last": rows[-1][0]},
        "scoreability_tracked": scoreability(n, floor),
        "note": ("card brief: 15k bars vs 8,000-bar floor leaves thin WF "
                 "windows (~1-2 by the brief's shorthand; formally the "
                 "validator still slices 5 windows of wf_bars/5 each — see "
                 "window_bars/test_bars_per_window for the real depth). "
                 "Verdict recorded here; H1 XAUUSD is NOT forced into any "
                 "fanout wave by this card."),
    }
    out = deep_dir / "audits" / "XAUUSD_H1_scoreability.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    tmp.replace(out)
    return doc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--symbols", default="EURUSD,GBPUSD,USDJPY")
    ap.add_argument("--out-dir",
                    default=str(_REPO_ROOT / "data/exports/market_bars_deep"))
    ap.add_argument("--live-db", default=None,
                    help="override live DB path (default: AYUMI_MARKET_DB, "
                    "else the repo-local data/ayumi_market.duckdb)")
    ap.add_argument("--snapshot-dir", default=None,
                    help="explicit snapshot dir (default per-run /tmp stamp)")
    ap.add_argument("--min-bars-h1", type=int, default=None,
                    help="override floor (default catalog.ADMISSION_MIN_BARS['H1'])")
    ap.add_argument("--force", action="store_true",
                    help="regenerate existing export files")
    args = ap.parse_args(argv)

    floor: int
    if args.min_bars_h1:
        floor = args.min_bars_h1
    else:
        try:
            from forex_bot.factory.templates.catalog import ADMISSION_MIN_BARS
            floor = ADMISSION_MIN_BARS["H1"]
        except Exception:
            floor = H1_FLOOR_FALLBACK

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    out_dir = Path(args.out_dir)

    print(f"[snapshot] taking torn-guarded snapshot of the live DB "
          f"(live DB never opened; writer untouched)...", flush=True)
    provenance = snapshot_market_db(live_db=args.live_db,
                                    snapshot_dir=args.snapshot_dir)
    print(f"[snapshot] sha256={provenance['snapshot_sha256']} "
          f"bytes={provenance['snapshot_bytes']} "
          f"torn_guard={provenance['torn_snapshot_guard']}", flush=True)

    import duckdb  # engine venv (storage v999 needs duckdb 2.0.0)
    con = duckdb.connect(provenance["snapshot_path"], read_only=True)
    prov_block = {k: provenance[k] for k in
                  ("snapshot_path", "snapshot_sha256", "snapshot_bytes",
                   "snapshot_taken_at", "torn_snapshot_guard", "checkpointed")}
    audits = []
    for sym in symbols:
        audit = export_symbol(con, sym, out_dir, floor, prov_block, args.force)
        audits.append(audit)
        sc = audit["scoreability"]
        print(f"[{sym}] H1 rows={audit['rows']['unique']} "
              f"({audit['covered_window_utc']['first']} .. "
              f"{audit['covered_window_utc']['last']}) "
              f"floor={floor} pass={sc['admission_pass']} "
              f"verdict={sc['verdict'].split(':')[0]}", flush=True)
    con.close()

    doc = xauusd_scoreability_doc(out_dir, floor)
    sct = doc["scoreability_tracked"]
    print(f"[XAUUSD] tracked H1 n={doc['n_bars']} floor={floor} "
          f"pass={sct['admission_pass']} window_bars={sct['window_bars']} "
          f"verdict={sct['verdict'].split(':')[0]}", flush=True)

    print(json.dumps({"schema": "h1_export_receipt_v1",
                      "generated_utc": datetime.now(timezone.utc).isoformat(),
                      "snapshot": prov_block,
                      "exports": [{k: a[k] for k in
                                   ("symbol", "exported_csv",
                                    "exported_csv_sha256", "rows",
                                    "covered_window_utc", "scoreability")}
                                  for a in audits],
                      "xauusd_scoreability": doc}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
