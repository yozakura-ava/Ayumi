#!/usr/bin/env python3
"""Data-depth admission gate CLI (card a0165343 AC2, AC3).

Prints the per-(symbol, timeframe) admission table from live market_bars
depth and exits NON-ZERO if any requested combo fails the rules -- the
fail-loud contract the fan-out runner (and the operator) relies on:

    exit 0 -- every requested combo is ADMITTED
    exit 1 -- at least one requested combo ADMISSION-FAILED (table shows why)

Usage:
    python scripts/check_data_admission.py --symbols XAUUSD --timeframes H1,M15,M5
    python scripts/check_data_admission.py --symbols XAUUSD --timeframes M5   # wave-1 M5 gate
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src" / "forex_bot"))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from data_admission import MIN_BARS, admission_report  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)-8s | %(message)s")
logger = logging.getLogger("check_data_admission")


def main() -> int:
    parser = argparse.ArgumentParser(description="Check fan-out data-depth admission")
    parser.add_argument("--symbols", default="XAUUSD", help="Comma-separated symbols")
    parser.add_argument(
        "--timeframes",
        default="H1,M15,M5",
        help="Comma-separated timeframes (allowed: " + ",".join(sorted(MIN_BARS)) + ")",
    )
    args = parser.parse_args()

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    timeframes = [t.strip().upper() for t in args.timeframes.split(",") if t.strip()]

    from backfill_bars_to_timescaledb import get_db_conn  # noqa: PLC0415

    conn = get_db_conn()
    try:
        report = admission_report(conn, symbols, timeframes)
    finally:
        conn.close()

    print("SYMBOL/TF        BARS     WINDOW    MIN_BARS  RESULT")
    failed: list[str] = []
    for key in sorted(report):
        st = report[key]
        months = st.window_months
        months_str = f"{months:.2f}mo" if months is not None else "n/a"
        print(
            f"{key:<16} {st.bar_count:>7}  {months_str:>8}  "
            f"{MIN_BARS.get(st.timeframe, '?'):>8}  "
            f"{'PASS' if st.passed else 'FAIL'}"
        )
        if not st.passed:
            failed.append(key)
            for reason in st.reasons:
                print(f"    - {reason}")

    if failed:
        print(f"\nADMISSION FAILED for {len(failed)} combo(s): {', '.join(failed)}")
        return 1
    print(f"\nAll {len(report)} requested combo(s) ADMITTED.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
