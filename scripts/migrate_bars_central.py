#!/usr/bin/env python3
"""Migrate historical bar CSVs into the central ayumi_market PostgreSQL DB.

Card 97b5a853-f41e-4679-978a-87e9ae03cb05 (DELEG-REF).

- Sources: data/exports/market_bars/{SYM}_{TF}_full.csv and
  data/exports/market_bars_deep/{SYM}_{TF}_full.csv.
- Load path: COPY into a per-run TEMP staging table, then
  INSERT ... ON CONFLICT (symbol_id, timeframe, ts_utc) DO NOTHING.
  Overlapping files (e.g. XAUUSD present in both dirs) dedup by PK.
- Every run recorded in backfill_log (range_start/range_end, row_counts, source).
- Credentials: password comes from env AYUMI_PGPASSWORD ONLY. Never hardcode,
  log, or persist it. Invoke like:
    AYUMI_PGPASSWORD=$(sudo -n cat /etc/postgresql/custom/ayumi_credentials.txt \
      | grep '^ayumi_admin:' | sed 's/^ayumi_admin: *//') \
      python3 scripts/migrate_bars_central.py --import-all
- Xeon (external 37-file parity set) is NOT handled here: log a
  status='pending-external' backfill_log row via --mark-pending-external.

Stdlib only (psql client is invoked as a subprocess); Python 3.14 compatible.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EXPORTS = REPO_ROOT / "data" / "exports"
SOURCE_LOCAL = "csv-migration-2026-11-11"
SOURCE_XEON = "xeon-migration-2026-11-11"

FILENAME_RE = re.compile(r"^(?P<symbol>[A-Z0-9]{3,8})_(?P<tf>M1|M5|M15|M30|H1|H4|D1|W1)(_full)?\.csv$")

PG_ENV_KEYS = ("AYUMI_PGPASSWORD", "AYUMI_PGHOST", "AYUMI_PGPORT", "AYUMI_PGDATABASE", "AYUMI_PGUSER")
PG_DEFAULTS = {
    "AYUMI_PGHOST": "100.90.23.97",
    "AYUMI_PGPORT": "5433",
    "AYUMI_PGDATABASE": "ayumi_market",
    "AYUMI_PGUSER": "ayumi_admin",
}


@dataclass
class FileStats:
    path: Path
    symbol: str
    timeframe: str
    rows_read: int = 0
    rows_bad: int = 0
    ts_min: datetime | None = None
    ts_max: datetime | None = None


@dataclass
class RunResult:
    stats: list[FileStats] = field(default_factory=list)
    inserted: int = 0
    skipped: int = 0

    def total_read(self) -> int:
        return sum(s.rows_read for s in self.stats)


def parse_filename(path: Path) -> tuple[str, str]:
    """Return (symbol, timeframe) from a bars CSV filename; raise on mismatch."""
    m = FILENAME_RE.match(path.name)
    if not m:
        raise ValueError(f"unrecognized bars filename: {path.name!r}")
    return m.group("symbol"), m.group("tf")


def parse_ts(raw: str) -> datetime:
    """Parse a CSV timestamp (YYYY-MM-DD HH:MM[:SS]) as UTC."""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw.strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    raise ValueError(f"unparseable timestamp: {raw!r}")


def parse_bar(row: dict) -> tuple[datetime, str, str, str, str, str] | None:
    """Validate one CSV row -> (ts, o, h, l, c, volume) or None if malformed."""
    try:
        ts = parse_ts(row["Date"])
        vals = [float(row[k]) for k in ("Open", "High", "Low", "Close", "Volume")]
    except (KeyError, ValueError):
        return None
    o, h, low, c, v = vals
    if not (h >= max(o, c) and low <= min(o, c)) or h < low:
        return None
    return (ts, repr(o), repr(h), repr(low), repr(c), repr(v))


def psql_env() -> dict:
    env = dict(os.environ)
    for k, v in PG_DEFAULTS.items():
        env.setdefault(k, v)
    missing = [k for k in PG_ENV_KEYS if not env.get(k)]
    if missing:
        raise SystemExit(f"missing env for psql: {missing} (set AYUMI_PGPASSWORD at minimum)")
    return env


def run_psql(env: dict, sql: str, stdin: bytes | None = None, post: str = "") -> str:
    child_env = dict(env)
    child_env["PGPASSWORD"] = env["AYUMI_PGPASSWORD"]
    payload = sql.encode() + b"\n" + (stdin or b"") + (post.encode() if post else b"")
    proc = subprocess.run(
        ["psql", "-h", env["AYUMI_PGHOST"], "-p", env["AYUMI_PGPORT"],
         "-U", env["AYUMI_PGUSER"], "-d", env["AYUMI_PGDATABASE"],
         "-v", "ON_ERROR_STOP=1", "-q", "-A", "-t"],
        input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=child_env,
    )
    if proc.returncode != 0:
        raise SystemExit(f"psql failed ({proc.returncode}): {proc.stderr.decode(errors='replace')[:800]}")
    return proc.stdout.decode()


def discover_files(exports_dir: Path) -> list[Path]:
    files: list[Path] = []
    for sub in ("market_bars", "market_bars_deep"):
        d = exports_dir / sub
        if d.is_dir():
            files.extend(sorted(d.glob("*_full.csv")))
    return files


def import_file(env: dict, path: Path, symbol: str, tf: str, symbol_id: int, source: str) -> tuple[FileStats, int]:
    """Stage one CSV via COPY, merge with ON CONFLICT DO NOTHING. Returns (stats, inserted)."""
    stats = FileStats(path=path, symbol=symbol, timeframe=tf)
    staged = io.StringIO()
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            stats.rows_read += 1
            bar = parse_bar(row)
            if bar is None:
                stats.rows_bad += 1
                continue
            ts, o, h, low, c, v = bar
            if stats.ts_min is None or ts < stats.ts_min:
                stats.ts_min = ts
            if stats.ts_max is None or ts > stats.ts_max:
                stats.ts_max = ts
            staged.write(f"{symbol_id}\t{tf}\t{ts.isoformat()}\t{o}\t{h}\t{low}\t{c}\t{v}\n")
    payload = staged.getvalue().encode() + b"\\.\n"  # terminate COPY data stream

    # psql reads the lines following COPY _stage FROM STDIN; as COPY data until
    # the \\. terminator, so the COPY must be the LAST statement of the prelude
    # and the INSERT/COMMIT must follow the terminator.
    prelude = f"""
    BEGIN;
    CREATE TEMP TABLE _stage (symbol_id int, timeframe text, ts_utc timestamptz,
                              o numeric, h numeric, l numeric, c numeric, volume numeric) ON COMMIT DROP;
    COPY _stage FROM STDIN;"""
    postlude = f"""
    INSERT INTO bars (symbol_id, timeframe, ts_utc, o, h, l, c, volume, source, quality_flags)
    SELECT symbol_id, timeframe, ts_utc, o, h, l, c, volume, '{source}', '{{}}'::jsonb
    FROM _stage
    ON CONFLICT (symbol_id, timeframe, ts_utc) DO NOTHING;
    COMMIT;"""
    before = int(run_psql(env, f"SELECT count(*) FROM bars WHERE symbol_id={symbol_id} AND timeframe='{tf}';").strip())
    run_psql(env, prelude, stdin=payload, post=postlude)
    after = int(run_psql(env, f"SELECT count(*) FROM bars WHERE symbol_id={symbol_id} AND timeframe='{tf}';").strip())
    inserted = after - before
    return stats, inserted


def get_symbol_ids(env: dict) -> dict[str, int]:
    out = run_psql(env, "SELECT symbol_id, symbol FROM instruments;")
    mapping: dict[str, int] = {}
    for line in out.splitlines():
        if "|" in line:
            sid, sym = line.split("|", 1)
            mapping[sym.strip()] = int(sid)
    return mapping


def log_run(env: dict, source: str, stats: list[FileStats], inserted: int, status: str = "done") -> None:
    row_counts = json.dumps({
        s.path.name: {
            "rows_read": s.rows_read, "rows_bad": s.rows_bad, "inserted": None,
            "ts_min": s.ts_min.isoformat() if s.ts_min else None,
            "ts_max": s.ts_max.isoformat() if s.ts_max else None,
        }
        for s in stats
    })
    lo = min((s.ts_min for s in stats if s.ts_min), default=None)
    hi = max((s.ts_max for s in stats if s.ts_max), default=None)
    sql = (
        "INSERT INTO backfill_log (symbol_id, timeframe, range_start, range_end, status, source, row_counts) "
        "VALUES (NULL, NULL, "
        + (f"'{lo.isoformat()}'::timestamptz, " if lo else "NULL, ")
        + (f"'{hi.isoformat()}'::timestamptz, " if hi else "NULL, ")
        + f"'{status}', '{source}', '{row_counts}'::jsonb);"
    )
    run_psql(env, sql)


def coverage_report(env: dict) -> str:
    sql = (
        "SELECT i.symbol, b.timeframe, count(*) AS rows, "
        "to_char(min(b.ts_utc) AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI') AS first_ts, "
        "to_char(max(b.ts_utc) AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI') AS last_ts "
        "FROM bars b JOIN instruments i USING (symbol_id) "
        "GROUP BY i.symbol, b.timeframe ORDER BY i.symbol, b.timeframe;"
    )
    return run_psql(env, sql)


def cmd_import(args: argparse.Namespace) -> int:
    env = psql_env()
    symbol_ids = get_symbol_ids(env)
    files = discover_files(Path(args.exports))
    if not files:
        raise SystemExit("no *_full.csv found under data/exports/{market_bars,market_bars_deep}")
    result = RunResult()
    unknown_symbols: set[str] = set()
    for path in files:
        symbol, tf = parse_filename(path)
        if symbol not in symbol_ids:
            unknown_symbols.add(symbol)
            print(f"SKIP (no instrument row): {path.name}", flush=True)
            continue
        stats, inserted = import_file(env, path, symbol, tf, symbol_ids[symbol], SOURCE_LOCAL)
        result.stats.append(stats)
        result.inserted += inserted
        result.skipped += stats.rows_read - stats.rows_bad - inserted
        print(f"{path.name}: read={stats.rows_read} bad={stats.rows_bad} inserted={inserted}", flush=True)
    log_run(env, SOURCE_LOCAL, result.stats, result.inserted)
    print(f"TOTAL inserted={result.inserted} skipped(dedup)={result.skipped} "
          f"unknown_symbols={sorted(unknown_symbols)}", flush=True)
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    env = psql_env()
    print(coverage_report(env))
    print("--- source line counts (incl header) ---")
    for path in discover_files(Path(args.exports)):
        with path.open("rb") as fh:
            n = sum(1 for _ in fh)
        print(f"{path.name}\t{n - 1}")
    return 0


def cmd_pending_external(args: argparse.Namespace) -> int:
    env = psql_env()
    parity = REPO_ROOT / "data" / "ayumi_market_migration.parity.tsv"
    symbols: set[str] = set()
    rows: dict[str, int] = {}
    with parity.open() as fh:
        header = fh.readline().rstrip("\n").split("\t")
        col = {name: i for i, name in enumerate(header)}
        for line in fh:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < len(header):
                continue
            sym = parts[col["symbol"]]
            symbols.add(sym)
            rows[f"{sym}_{parts[col['timeframe']]}"] = int(parts[col["csv_rows"]])
    known = get_symbol_ids(env)
    unknown = sorted(s for s in symbols if s not in known)
    stats = [FileStats(path=parity, symbol=s, timeframe="*", rows_read=rows.get(f"{s}_{tf}", 0))
             for s in unknown for tf in ("D1", "H4", "H1", "M15", "M5")]
    log_run(env, SOURCE_XEON, stats, 0, status="pending-external")
    print(f"logged pending-external: unknown_symbols={unknown}", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--exports", default=str(DEFAULT_EXPORTS))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("import-all", help="import local CSVs into bars")
    sub.add_parser("verify", help="print coverage table + source counts")
    sub.add_parser("mark-pending-external", help="log xeon parity remainder as pending-external")
    args = ap.parse_args(argv)
    if args.cmd == "import-all":
        return cmd_import(args)
    if args.cmd == "verify":
        return cmd_verify(args)
    return cmd_pending_external(args)


if __name__ == "__main__":
    sys.exit(main())
