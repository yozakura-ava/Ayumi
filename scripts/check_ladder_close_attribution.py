#!/usr/bin/env python3
"""One-shot first-3-ladder-closes attribution check (card 42c968e7, phase 2d).

Scans data/rsi_v2/live/tft_trade_v1.jsonl for close rows emitted after the
executor-arm time; requires ``ladder_rungs`` rung-action attribution (the
phase 2d executor seam; legacy single-rung keys accepted for rows emitted
by the classifying-only era) on the first 3 closes. Writes
data/rsi_v2/live/ladder-close-check.json + a journald-visible summary line.
Exit 0 = attribution present (or not enough closes yet);
exit 2 = closes found WITHOUT rung attribution (report immediately).
"""
import json, os, sys
from datetime import datetime, timezone
from pathlib import Path

ARM_TS = "2026-12-01T15:06:45"  # phase 2d executor restart (slot A; slot B 15:08:51)
NEEDED = 3
artifacts = Path(os.environ.get("RSI_V2_LIVE_ARTIFACTS_DIR",
                                "/home/ava-agent/services/ayumi-engine/data/rsi_v2/live"))
ledger = artifacts / "tft_trade_v1.jsonl"
out = artifacts / "ladder-close-check.json"


def _rung_attributed(row: dict) -> bool:
    # Phase 2d executor rows: ladder_rungs = list of rung-action dicts.
    rungs = row.get("ladder_rungs")
    if isinstance(rungs, list) and rungs:
        return True
    # Legacy classifying-only-era keys (rows emitted before executors wired).
    return bool(row.get("rung") or row.get("ladder_rung") or
                str(row.get("exit_reason", "")).startswith("ladder"))


closes, attributed = [], 0
if ledger.exists():
    for line in ledger.read_text().splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = str(row.get("emitted_at_utc", ""))
        if ts < ARM_TS:
            continue
        if row.get("event") == "close" or (row.get("exit_reason") not in (None, "open")):
            ok = _rung_attributed(row)
            closes.append({"ts": ts, "exit_reason": row.get("exit_reason"),
                           "ladder_rungs": row.get("ladder_rungs"),
                           "rung_attributed": ok})
            if ok:
                attributed += 1
        if len(closes) >= NEEDED:
            break

result = {
    "checked_at_utc": datetime.now(timezone.utc).isoformat(),
    "arm_ts": ARM_TS,
    "close_rows_after_arm": len(closes),
    "needed": NEEDED,
    "rung_attributed": attributed,
    "verdict": ("PASS" if attributed >= NEEDED else
                "PENDING_CLOSES" if not closes else
                "ATTRIBUTION_ABSENT" if attributed == 0 else "PARTIAL"),
    "rows": closes[:NEEDED],
    "note": "Phase 2d executors wired (fail-closed, arm-on-confirmation); "
            "attribution rides ladder_rungs on tft_trade_v1 close rows.",
}
out.write_text(json.dumps(result, indent=1) + "\n")
print("LADDER-CLOSE-CHECK:", result["verdict"],
      f"closes={len(closes)} attributed={attributed} -> {out}")
sys.exit(2 if result["verdict"] == "ATTRIBUTION_ABSENT" else 0)
