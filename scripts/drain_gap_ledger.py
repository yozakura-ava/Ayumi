#!/usr/bin/env python3
"""Standalone gap_ledger drain runner — engine write path only (card f96d9981).

Drains the gap_ledger of a DuckDB market store through MarketDuckDbWriter
(the engine's single-writer class): pending rows already covered by stored
bars are marked 'superseded' (Rin L3 pickup semantics — never re-backfill
covered ranges); uncovered rows stay honestly pending unless a history
fetch is wired.

Two run modes:

* coverage-only (default): no cTrader access at all. Safe to run whenever
  the single-writer lock is free — e.g. after the engine soak window.
  Rows needing real backfill stay 'pending' and are reported.

* fetch-backed (--fetch-seed-demo): ONLY for /tmp scratch copies. Wires a
  synthetic bar generator as the history fetch to demonstrate the full
  drain lifecycle end to end. NEVER pointed at the live DB by drill
  discipline; the REAL fetch-backed drain runs IN-ENGINE via
  adapters.ctrader.collector.run_gap_drain (borrow_market_client — the
  single cTrader session), not from this script.

Exit codes: 0 pass complete — covered rows were superseded and any
remaining non-terminal rows are honestly reported (coverage-only mode
does NOT fail while 'pending'/'partial' rows await a real fetch); 3 could
not acquire the single-writer lock (engine owns it — do NOT disrupt the
engine, retry after the lock frees); 1 usage/IO errors.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "forex_bot"))

from adapters.ctrader.collector import GapLedgerDrainer  # noqa: E402
from storage.market_duckdb_writer import MarketDuckDbWriter  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="drain_gap_ledger",
        description=(
            "Coverage-only gap_ledger drain through the engine write path "
            "(MarketDuckDbWriter single-writer). Fetch-backed drains belong "
            "in-engine via run_gap_drain (shared-connection borrow)."
        ),
    )
    p.add_argument("--db", required=True, type=Path, help="DuckDB market store")
    p.add_argument(
        "--fetch-seed-demo", action="store_true",
        help="SCRATCH COPIES ONLY: wire a synthetic fetch to demonstrate the "
        "full drain lifecycle (never the live DB).",
    )
    return p


def _synthetic_fetch(symbol, timeframe, start_ts, end_ts):
    """Drill-only bar generator: one synthetic bar per expected slot."""
    from adapters.ctrader.collector import missing_units
    from storage.market_duckdb_writer import timeframe_seconds

    step = timeframe_seconds(timeframe)
    slot = start_ts if start_ts % step == 0 else start_ts + (step - start_ts % step)
    bars = []
    price = 1.0
    while slot <= end_ts:
        bars.append({"ts": slot, "open": price, "high": price + 0.5,
                     "low": price - 0.5, "close": price + 0.1, "volume": 1.0})
        price += 0.01
        slot += step
    return bars


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    if not args.db.exists():
        print(f"error: database not found: {args.db}", file=sys.stderr)
        return 1
    if args.fetch_seed_demo and "scratch" not in str(args.db) and "/tmp" not in str(args.db):
        print(
            "error: --fetch-seed-demo is for /tmp scratch copies only "
            "(single-writer + drill discipline); the real fetch-backed drain "
            "runs in-engine via run_gap_drain",
            file=sys.stderr,
        )
        return 1

    try:
        writer = MarketDuckDbWriter(args.db)
    except RuntimeError as exc:
        # Engine holds the single-writer lock: do NOT disrupt the engine.
        print(f"locked: single-writer lock held — retry after it frees: {exc}",
              file=sys.stderr)
        return 3

    try:
        before = {}
        for row in writer.gap_rows(statuses=("pending", "partial", "resolved", "superseded")):
            before[row["status"]] = before.get(row["status"], 0) + 1
        print(json.dumps({"phase": "before", "gap_ledger": before}))

        fetch = _synthetic_fetch if args.fetch_seed_demo else None
        report = GapLedgerDrainer(writer, fetch_bars=fetch).drain_pending()
        compact = {k: v for k, v in report.items() if k != "rows"}
        print(json.dumps({"phase": "drain", **compact}))
        for row in report["rows"][:40]:
            print(json.dumps({"row": row}))

        after = {}
        for row in writer.gap_rows(statuses=("pending", "partial", "resolved", "superseded")):
            after[row["status"]] = after.get(row["status"], 0) + 1
        print(json.dumps({"phase": "after", "gap_ledger": after}))
        return 0
    finally:
        writer.close()


if __name__ == "__main__":
    sys.exit(main())
