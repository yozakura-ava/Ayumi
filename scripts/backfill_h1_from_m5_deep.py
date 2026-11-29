#!/usr/bin/env python3
"""H1 deep-history backfill into a DuckDB SNAPSHOT (card 2a97164d).

Resamples the pinned M15+M5 deep exports
(``data/exports/market_bars_deep/<SYM>_M{15,5}_full.csv``) into hourly bars and
upserts them into a *snapshot copy* of the canonical DuckDB with
``source='m5-m15-resample-deep-export'`` provenance.

SAFETY CONTRACT (card 2a97164d / plan risk R2):
* NEVER point ``--db`` at the live canonical ``data/ayumi_market.duckdb`` —
  the live writer (storage.market_duckdb_writer) holds the single-writer
  lock.  This tool is only valid against a verified snapshot copy; the
  snapshot→canonical promotion is a separate one-command step deferred to an
  owner-gated writer-coordination window.
* Timestamps are epoch-seconds UTC floored to the hour, matching the
  alignment of existing rows (all existing bars satisfy ts % 3600 == 0).

TimescaleDB drift note: scripts/backfill_bars_to_timescaledb.py targets the
TimescaleDB ``market_bars`` hypertable via psycopg2 (separate substrate) and
was intentionally NOT unified with this DuckDB path — different engine,
different DSN handling; unifying is out of scope for card 2a97164d.

Usage:
    .venv/bin/python3 scripts/backfill_h1_from_m5_deep.py \
        --db data/snapshots/ayumi_market_h1_backfill.duckdb \
        --exports-dir data/exports/market_bars_deep
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from pathlib import Path

try:
    import duckdb
except ImportError:  # pragma: no cover
    sys.exit("duckdb module required — run inside the repo .venv")

SOURCE_TAG = "m5-m15-resample-deep-export"
BUCKET_SECONDS = 3600


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--db", required=True, help="DuckDB SNAPSHOT path (never the live canonical file)")
    p.add_argument("--exports-dir", required=True, type=Path)
    p.add_argument("--symbols", default="EURUSD,GBPUSD,USDJPY,XAUUSD")
    p.add_argument("--dry-run", action="store_true", help="aggregate only, print counts, no DB writes")
    return p.parse_args()


def resample_files(paths: list[Path]) -> dict[int, tuple[float, float, float, float, float]]:
    """M5/M15 CSV rows -> {hour_epoch: (open, high, low, close, volume)}.

    All input bars are floored to the hour.  For hours present in multiple
    inputs the LAST file in ``paths`` wins (higher-resolution source listed
    last), so M5 never double-counts against M15 for the same hour.
    """
    rows: list[tuple[int, dict]] = []
    for path in paths:
        with path.open(newline="") as fh:
            for row in csv.DictReader(fh):
                rows.append((_parse_date(row["Date"]), row))

    buckets: dict[int, list[tuple[int, dict]]] = defaultdict(list)
    for ts, row in rows:
        buckets[ts // BUCKET_SECONDS * BUCKET_SECONDS].append((ts, row))

    out: dict[int, tuple[float, float, float, float, float]] = {}
    for hour, brs in buckets.items():
        brs.sort(key=lambda x: x[0])
        rs = [r for _, r in brs]
        out[hour] = (  # last file in paths wins per bucket (no double-count)
            float(rs[0]["Open"]),
            max(float(r["High"]) for r in rs),
            min(float(r["Low"]) for r in rs),
            float(rs[-1]["Close"]),
            sum(float(r["Volume"] or 0) for r in rs),
        )
    return out


def _parse_date(raw: str) -> int:
    from datetime import datetime, timezone

    fmt = "%Y-%m-%d %H:%M:%S" if raw.count(":") == 2 else "%Y-%m-%d %H:%M"
    return int(datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc).timestamp())


def main() -> int:
    args = parse_args()
    if not args.db.endswith(".duckdb") or "snapshot" not in str(Path(args.db).parent):
        print(f"REFUSING: --db must point inside a snapshots/ dir, got {args.db}", file=sys.stderr)
        return 2
    symbols = [s.strip().upper() for s in args.symbols.split(",")]

    if not args.dry_run:
        import duckdb as _d  # noqa: F401 - guard only opens below
        con = _d.connect(args.db)
        con.execute(
            "CREATE TEMP TABLE temp_stage (symbol VARCHAR, ts BIGINT, o DOUBLE, "
            "h DOUBLE, l DOUBLE, c DOUBLE, v DOUBLE)"
        )

    for symbol in symbols:
        csv_paths = sorted(args.exports_dir.glob(f"{symbol}_M*_full.csv"))
        csv_paths = [p for p in csv_paths if "_M" in p.stem and p.stem.split("_M")[1].split("_")[0] in ("5", "15")]
        if not csv_paths:
            print(f"{symbol}: SKIP (no M5/M15 exports)")
            continue
        hourly = resample_files(csv_paths)
        if args.dry_run:
            print(f"{symbol}: would upsert {len(hourly)} H1 bars (dry-run)")
            continue
        con.executemany(
            "INSERT INTO temp_stage VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                [symbol, hour, o, hi, lo, c, v]
                for hour, (o, hi, lo, c, v) in sorted(hourly.items())
            ],
        )
        con.execute(
            "INSERT INTO bars (symbol, timeframe, timestamp_utc, open, high, low, "
            "close, volume, source, quality_flags) "
            "SELECT symbol, 'H1', ts, o, h, l, c, v, ?, NULL FROM temp_stage "
            "ON CONFLICT (symbol, timeframe, timestamp_utc) DO UPDATE SET "
            "open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low, "
            "close = EXCLUDED.close, volume = EXCLUDED.volume, "
            "source = EXCLUDED.source, quality_flags = EXCLUDED.quality_flags, "
            "updated_at = now()",
            [SOURCE_TAG],
        )
        con.execute("DELETE FROM temp_stage")
        total = con.execute(
            "SELECT count(*) FROM bars WHERE symbol = ? AND timeframe = 'H1'",
            [symbol],
        ).fetchone()[0]
        print(f"{symbol}: upserted {len(hourly)} H1 bars from "
              f"{','.join(p.name for p in csv_paths)}; total H1 now {total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
