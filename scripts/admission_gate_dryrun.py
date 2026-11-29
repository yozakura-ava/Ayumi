#!/usr/bin/env python3
"""Admission-gate dry-run against a DuckDB SNAPSHOT (card 2a97164d, risk R2).

Imports the wave-path per-(symbol, TF) data-depth admission rule
(``ADMISSION_MIN_BARS`` from src/forex_bot/factory/templates/catalog.py,
card a0165343) and evaluates it against H1 bar counts read from a snapshot
copy of the canonical DuckDB.  Read-only; never opens the live DB.

Usage:
    .venv/bin/python3 scripts/admission_gate_dryrun.py \
        --db data/snapshots/ayumi_market_h1_backfill.duckdb
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import duckdb

_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_root / "src"))
sys.path.insert(0, str(_root / "src" / "forex_bot"))
from forex_bot.factory.templates.catalog import ADMISSION_MIN_BARS  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--db", required=True, help="DuckDB SNAPSHOT path")
    p.add_argument("--symbols", default="EURUSD,GBPUSD,USDJPY,XAUUSD")
    args = p.parse_args()

    con = duckdb.connect(args.db, read_only=True)
    symbols = [s.strip().upper() for s in args.symbols.split(",")]
    required = ADMISSION_MIN_BARS["H1"]
    rows = con.sql(
        "SELECT symbol, count(*) FROM bars WHERE timeframe = 'H1' GROUP BY 1"
    ).fetchall()
    counts = {s: n for s, n in rows}

    failed = []
    for s in symbols:
        n = counts.get(s, 0)
        verdict = "PASS" if n >= required else "FAIL"
        if verdict == "FAIL":
            failed.append(s)
        print(f"{s}: H1 bars={n} required>={required} -> {verdict}")
    print(f"gate: ADMISSION_MIN_BARS['H1']={required} (source card "
          f"{'a0165343'}); symbols={','.join(symbols)}; db={args.db}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
