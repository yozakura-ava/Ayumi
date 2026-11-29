#!/usr/bin/env python3
"""Read-only bar-freshness checker for data/ayumi_market.duckdb (card eb9b192a).

Answers one question per (symbol, timeframe): how old is the newest bar,
and is it within the freshness budget? Prints a per-symbol table with
max(timestamp_utc) and an age verdict; exits 1 when any requested symbol
is stale, missing, or the database cannot be opened. Exit 0 means every
requested symbol passed.

This is the collection==consumption proof for the fx data path: it reads
back from the same DuckDB file the engine reads, through a read-only
connection — it never writes, migrates, or creates the database.

Usage:
    python scripts/check_bar_freshness.py \
        --db data/ayumi_market.duckdb \
        --symbols XAUUSD,EURUSD,GBPUSD,USDJPY \
        --timeframe H1 --max-age-days 7

Concurrent-reader path (card bf48b0ca): the live DB is single-writer
(fcntl/DuckDB file lock held by the engine writer). A direct read-only
open fails while the writer holds the lock, so this script falls back
to a pinned snapshot: it copies the DB file (+ its ``.wal``) into
``--snapshot-dir`` (default: ``<db>.snapshot/``), opens the COPY
read-write once to replay the WAL and checkpoint, then reads verdicts
from that pinned copy. The live DB itself is never opened read-write
here — the copy is the writer's property-safe view. Operational
procedure, manual equivalent::

    cp data/ayumi_market.duckdb* /tmp/snap/
    python -c "import duckdb; c=duckdb.connect('/tmp/snap/ayumi_market.duckdb');
               c.execute('CHECKPOINT'); c.close()"
    python scripts/check_bar_freshness.py --db /tmp/snap/ayumi_market.duckdb ...
"""

from __future__ import annotations

import argparse
import datetime as _dt
import sys
from pathlib import Path
from typing import Iterable

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "forex_bot"))

from forex_bot.storage.duckdb_reader import open_reader  # noqa: E402

SECONDS_PER_DAY = 86400.0


def open_reader_connection(
    db_path: Path, snapshot_dir: Path | None
) -> tuple[duckdb.DuckDBPyConnection, Path, str]:
    """Open a read connection: direct read-only first, snapshot fallback.

    Delegates to the shared lock-aware reader utility (card 35e8242c);
    kept as a thin alias so the CLI and any external callers keep the
    same signature.
    """
    return open_reader(db_path, snapshot_dir=snapshot_dir)


def check_one(
    con: duckdb.DuckDBPyConnection,
    *,
    symbol: str,
    timeframe: str,
    max_age_days: float,
    now_utc: _dt.datetime,
) -> dict:
    """Return the freshness verdict for one (symbol, timeframe) slice.

    Verdicts: FRESH (newest bar within budget), STALE (older than the
    budget), or MISSING (no rows at all for the slice).
    """
    row = con.execute(
        "SELECT MAX(timestamp_utc) FROM bars WHERE symbol = ? AND timeframe = ?",
        [symbol, timeframe],
    ).fetchone()
    max_ts = row[0] if row else None
    if max_ts is None:
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "max_timestamp_utc": None,
            "age_days": None,
            "verdict": "MISSING",
        }
    age_days = (now_utc.timestamp() - float(max_ts)) / SECONDS_PER_DAY
    verdict = "FRESH" if age_days <= max_age_days else "STALE"
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "max_timestamp_utc": _dt.datetime.fromtimestamp(
            int(max_ts), tz=_dt.timezone.utc
        ).isoformat(),
        "age_days": round(age_days, 2),
        "verdict": verdict,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="check_bar_freshness",
        description=(
            "Read-only freshness check: per-symbol max(timestamp_utc) and "
            "age verdict from a DuckDB bars table. Exit 1 on any stale/"
            "missing symbol."
        ),
    )
    p.add_argument(
        "--db",
        required=True,
        type=Path,
        help="Path to the DuckDB (opened read-only; never created).",
    )
    p.add_argument(
        "--symbols",
        required=True,
        help="Comma-separated symbols, e.g. XAUUSD,EURUSD,GBPUSD,USDJPY.",
    )
    p.add_argument(
        "--snapshot-dir",
        type=Path,
        default=None,
        help=(
            "Directory for the pinned snapshot copy used when the live DB "
            "is locked by the writer (default: <db>.snapshot/)."
        ),
    )
    p.add_argument(
        "--timeframe", default="H1", help="Timeframe to check (default: H1)."
    )
    p.add_argument(
        "--max-age-days",
        type=float,
        default=7.0,
        help="Freshness budget in days (default: 7).",
    )
    return p


def main(argv: Iterable[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    if not symbols:
        print("error: --symbols is empty", file=sys.stderr)
        return 1

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"error: database not found: {db_path}", file=sys.stderr)
        return 1

    now_utc = _dt.datetime.now(_dt.timezone.utc)
    try:
        con, eff_path, source = open_reader_connection(db_path, args.snapshot_dir)
    except duckdb.Error as exc:
        print(f"error: cannot open {db_path} (direct or snapshot): {exc}", file=sys.stderr)
        return 1
    if source == "snapshot":
        print(f"note: live DB locked — reading pinned snapshot copy: {eff_path}", file=sys.stderr)

    try:
        try:
            results = [
                check_one(
                    con,
                    symbol=s,
                    timeframe=args.timeframe,
                    max_age_days=args.max_age_days,
                    now_utc=now_utc,
                )
                for s in symbols
            ]
        except duckdb.Error as exc:
            # e.g. a database without the canonical bars table
            print(f"error: query failed against {db_path}: {exc}", file=sys.stderr)
            return 1
    finally:
        con.close()

    width = max(len(s) for s in symbols + ["symbol"])
    print(
        f"db={db_path} source={source} timeframe={args.timeframe} "
        f"max_age_days={args.max_age_days:g} "
        f"checked_at={now_utc.isoformat(timespec='seconds')}"
    )
    print(f"{'symbol':<{width}}  {'max_timestamp_utc':<25}  {'age_days':>8}  verdict")
    for r in results:
        ts = r["max_timestamp_utc"] if r["max_timestamp_utc"] is not None else "-"
        age = "-" if r["age_days"] is None else f"{r['age_days']:.2f}"
        print(f"{r['symbol']:<{width}}  {ts:<25}  {age:>8}  {r['verdict']}")
    n_fresh = sum(1 for r in results if r["verdict"] == "FRESH")
    overall = "FRESH" if n_fresh == len(results) else "STALE"
    print(f"overall: {overall} ({n_fresh}/{len(results)} within {args.max_age_days:g}d)")
    return 0 if overall == "FRESH" else 1


if __name__ == "__main__":
    sys.exit(main())
