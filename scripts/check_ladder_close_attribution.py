#!/usr/bin/env python3
"""Ladder-close attribution check (card 42c968e7 phase 2d; refreshed card 5abdffff).

Scans data/rsi_v2/live/tft_trade_v1.jsonl for close rows emitted after the
ladder tiering ARM time; requires ``ladder_rungs`` rung-action attribution
(the phase 2d executor seam; legacy single-rung keys accepted for rows
emitted by the classifying-only era). Writes
data/rsi_v2/live/ladder-close-check.json + a journald-visible summary line.

Arm time resolution (first match wins):
  1. ``--arm-ts`` CLI argument (ISO-8601; naive treated as UTC)
  2. ``AYUMI_LADDER_ARM_TS`` environment variable
  3. newest ``Logging initialized`` line in the engine log
     (``AYUMI_ENGINE_LOG`` or ``<repo>/logs/forward_test.log``)

All close rows after the arm time are inspected (no first-3 truncation).

Exit-code contract:
  0 = attribution present (>= NEEDED closes, all attributed), or not enough
      closes yet (< NEEDED), or no closes after arm at all
  2 = at least one post-arm close WITHOUT rung attribution
"""
import argparse
import json
import os
import sys

from rsi_v2.exit_ledger import is_superseded
from datetime import datetime, timezone
from pathlib import Path

NEEDED = 3
artifacts = Path(os.environ.get(
    "RSI_V2_LIVE_ARTIFACTS_DIR",
    "/home/ava-agent/services/ayumi-engine/data/rsi_v2/live"))
ledger = artifacts / "tft_trade_v1.jsonl"
out = artifacts / "ladder-close-check.json"


def _parse_ts(value: str) -> datetime | None:
    """Parse ISO-8601; naive timestamps are treated as UTC. None on failure."""
    value = str(value).strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _resolve_engine_log() -> Path:
    override = os.environ.get("AYUMI_ENGINE_LOG")
    if override:
        return Path(override)
    # artifacts dir is <repo>/data/rsi_v2/live -> repo root is parents[2]
    return artifacts.parents[2] / "logs" / "forward_test.log"


def _arm_ts_from_log(log_path: Path) -> datetime | None:
    """Newest 'Logging initialized' line in the engine log, as UTC."""
    if not log_path.exists():
        return None
    newest: datetime | None = None
    for line in log_path.read_text(errors="replace").splitlines():
        if "Logging initialized" not in line:
            continue
        ts = _parse_ts(line[:19])
        if ts is not None and (newest is None or ts > newest):
            newest = ts
    return newest


def resolve_arm_ts(cli_value: str | None) -> tuple[datetime | None, str]:
    """Arm time with precedence CLI arg > AYUMI_LADDER_ARM_TS > engine log.

    Returns (arm_ts_or_None, source_label)."""
    for value, source in ((cli_value, "cli"),
                          (os.environ.get("AYUMI_LADDER_ARM_TS"), "env")):
        if value:
            ts = _parse_ts(value)
            if ts is not None:
                return ts, source
    ts = _arm_ts_from_log(_resolve_engine_log())
    if ts is not None:
        return ts, "log"
    return None, "none"


def _rung_attributed(row: dict) -> bool:
    # Phase 2d executor rows: ladder_rungs = list of rung-action dicts.
    rungs = row.get("ladder_rungs")
    if isinstance(rungs, list) and rungs:
        return True
    # Legacy classifying-only-era keys (rows emitted before executors wired).
    return bool(row.get("rung") or row.get("ladder_rung") or
                str(row.get("exit_reason", "")).startswith("ladder"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm-ts", default=None,
                        help="Ladder arm time (ISO-8601); overrides "
                             "AYUMI_LADDER_ARM_TS and the engine log.")
    args = parser.parse_args()

    arm_ts, arm_source = resolve_arm_ts(args.arm_ts)

    closes, attributed = [], 0
    ledger_rows = []
    if ledger.exists():
        ledger_rows = [json.loads(x) for x in ledger.read_text().splitlines() if x.strip()]
    if ledger.exists() and arm_ts is not None:
        for line in ledger.read_text().splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = _parse_ts(str(row.get("emitted_at_utc", "")))
            if ts is None or ts < arm_ts:
                continue
            if row.get("event") == "close" and not is_superseded(row, ledger_rows) or \
                    (row.get("exit_reason") not in (None, "open")) and not is_superseded(row, ledger_rows):
                ok = _rung_attributed(row)
                closes.append({"ts": str(row.get("emitted_at_utc")),
                               "exit_reason": row.get("exit_reason"),
                               "ladder_rungs": row.get("ladder_rungs"),
                               "rung_attributed": ok})
                if ok:
                    attributed += 1

    unattributed = len(closes) - attributed
    if unattributed > 0:
        verdict = "ATTRIBUTION_ABSENT" if attributed == 0 else "PARTIAL"
    elif attributed >= NEEDED:
        verdict = "PASS"
    else:
        verdict = "PENDING_CLOSES"

    result = {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "arm_ts": arm_ts.isoformat() if arm_ts else None,
        "arm_ts_source": arm_source,
        "close_rows_after_arm": len(closes),
        "needed": NEEDED,
        "rung_attributed": attributed,
        "verdict": verdict,
        "rows": closes[:NEEDED],
        "note": "Ladder tiering arm (fail-closed, arm-on-confirmation); "
                "attribution rides ladder_rungs on tft_trade_v1 close rows.",
    }
    out.write_text(json.dumps(result, indent=1) + "\n")
    print("LADDER-CLOSE-CHECK:", result["verdict"],
          f"closes={len(closes)} attributed={attributed} -> {out}")
    sys.exit(2 if result["verdict"] in ("ATTRIBUTION_ABSENT", "PARTIAL") else 0)


if __name__ == "__main__":
    sys.exit(main())
