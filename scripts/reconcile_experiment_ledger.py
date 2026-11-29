#!/usr/bin/env python3
"""Reconcile the experiment ledger (pilot C1, REQ ate-7).

Pairs attempt_started rows with terminal events (completed/failed/interrupted).
Orphan attempt-starts (process crash, SIGKILL) are reported as
``outcome_unknown`` — never invented. Prints the reconciliation report and
writes it to data/research/experiment_ledger_reconcile_<ts>.txt.

Usage: python scripts/reconcile_experiment_ledger.py [--ledger PATH]
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from forex_bot.quant.experiment_ledger import LEDGER_PATH, format_report, reconcile  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ledger", default=str(LEDGER_PATH))
    args = ap.parse_args()
    rep = reconcile(Path(args.ledger))
    report = format_report(rep)
    print(report)
    out = (REPO_ROOT / "data" / "research"
           / f"experiment_ledger_reconcile_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.txt")
    out.write_text(report + "\n", encoding="utf-8")
    print(f"\n[report saved: {out}]", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
