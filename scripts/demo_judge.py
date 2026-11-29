#!/usr/bin/env python3
"""Read-only demo-judge CLI (card 8a5394f9).

Re-derives judge state from a trades.jsonl (frozen-schema events), prints a
per-strategy table, exits 0. NEVER writes engine state: no state.json,
no receipts.jsonl, no disable.json, no meta.json — every write path is
suppressed via DemoJudge(read_only=True) and the script itself only prints.

Usage:
    python3 scripts/demo_judge.py                       # defaults from config/demo_judge.yaml
    python3 scripts/demo_judge.py --trades PATH --as-of 2026-11-02T18:00:00+00:00
    python3 scripts/demo_judge.py --json

DELEG-REF: 8a5394f9-e51f-4bc6-8887-8a46c2221b8c
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from forex_bot.demo_judge import derive_state, load_demo_config  # noqa: E402


def _load_events(trades_path: str) -> tuple[list[dict[str, object]], int]:
    events: list[dict[str, object]] = []
    malformed = 0
    with open(trades_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                malformed += 1
    return events, malformed


def _fmt_row(cols: list[str], widths: list[int]) -> str:
    return "  ".join(c.rjust(w) for c, w in zip(cols, widths, strict=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only wave-5 demo-judge re-derivation.")
    parser.add_argument("--trades", default=None, help="Path to trades.jsonl (default: config value)")
    parser.add_argument("--config", default=None, help="Path to demo_judge.yaml (default: config/demo_judge.yaml)")
    parser.add_argument("--as-of", default=None, help="ISO timestamp to judge as of (default: now UTC)")
    parser.add_argument("--json", action="store_true", help="Print derived state as JSON instead of a table")
    args = parser.parse_args(argv)

    cfg = load_demo_config(args.config)
    if args.as_of:
        as_of = datetime.fromisoformat(args.as_of)
        if as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=timezone.utc)
    else:
        as_of = datetime.now(timezone.utc)

    trades_path = args.trades or str(cfg["trades_path"])
    if not Path(trades_path).exists():
        print(f"demo-judge: no trades file at {trades_path} — nothing to judge (read-only, exit 0)")
        return 0

    events, malformed = _load_events(trades_path)
    judge = derive_state(events, cfg, now=as_of)
    strategies = judge.state["strategies"]
    account = judge.account_day

    if args.json:
        payload = {
            "as_of": as_of.astimezone(timezone.utc).isoformat(),
            "trades_path": trades_path,
            "events": len(events),
            "malformed_lines": malformed,
            "baseline_usd": judge.baseline,
            "account_day": account,
            "strategies": strategies,
        }
        print(json.dumps(payload, indent=2, default=str))
        return 0

    print("demo-judge (read-only re-derivation — no engine state written)")
    print(f"  as-of:    {as_of.astimezone(timezone.utc).isoformat()}")
    print(f"  trades:   {trades_path} ({len(events)} events, {malformed} malformed skipped)")
    print(f"  baseline: {judge.baseline:.2f} USD")
    day = account.get("date") or "-"
    print(f"  account day (UTC): {day}  pnl={account.get('pnl', 0.0):.2f} USD")
    print()

    widths = [24, 7, 12, 6, 5, 7, 7, 8, 12, 19]
    header = [
        "strategy", "enabled", "realized_usd", "closed", "wins", "wr_pct",
        "dd_pct", "consec", "disabled_by", "r4_flagged_at",
    ]
    print(_fmt_row(header, widths))
    for cid in sorted(strategies):
        entry = strategies[cid]
        closed = int(entry["closed_trades"])
        wr = (100.0 * int(entry["wins"]) / closed) if closed else 0.0
        r4 = (judge.meta.get(cid) or {}).get("r4_flagged_at") or "-"
        consec = judge.effective_consec(cid)
        print(
            _fmt_row(
                [
                    str(cid)[:24],
                    "yes" if entry["enabled"] else "NO",
                    f"{float(entry['realized_usd']):.2f}",
                    str(closed),
                    str(int(entry["wins"])),
                    f"{wr:.1f}",
                    f"{float(entry['dd_pct']):.2f}",
                    str(consec),
                    str(entry["disabled_by"] or "-")[:12],
                    str(r4)[:19],
                ],
                widths,
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
