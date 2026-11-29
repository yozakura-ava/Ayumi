#!/usr/bin/env python3
"""hopper-anomaly-nightly — G5 Forward-Test Anomaly Detector CLI (cron entry point).

Reads per-strategy forward-test health snapshots (JSON or JSONL; single
snapshot dict or list of dicts with keys per
``forex_bot.hopper.generators.g5_forward_test_anomaly.detect_anomalies``)
and emits linted hopper briefs for anomalies (Sharpe decay, session WR
divergence, drawdown breach, trade-count starvation). Dedupes against
existing ``docs/edges/ft-anomaly-*.md`` briefs.

This script EMITS ONLY — it never promotes (hopper Wave-1 calibration mode;
auto-promote gate closed).

Usage (repo root, cron-suitable — exit 0 unless a real error):
    python scripts/hopper_anomaly_nightly.py [--input PATH] [--write-dir DIR] [--dry-run]

Default input: data/forward_test_health.json|jsonl (override with --input).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

from forex_bot.hopper.generators.g5_forward_test_anomaly import ForwardTestAnomalyDetector  # noqa: E402
from forex_bot.hopper.log import HopperLog  # noqa: E402

DEFAULT_INPUTS = [
    REPO / "data" / "forward_test_health.json",
    REPO / "data" / "forward_test_health.jsonl",
]
DEFAULT_WRITE_DIR = REPO / "docs" / "edges"


def load_snapshots(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        return [json.loads(ln) for ln in text.splitlines() if ln.strip()]
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get("snapshots", [data])
    return list(data)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", type=Path, help="JSON/JSONL file with forward-test health snapshots")
    ap.add_argument("--write-dir", type=Path, default=DEFAULT_WRITE_DIR)
    ap.add_argument("--dry-run", action="store_true", help="report anomalies without writing briefs")
    args = ap.parse_args()

    path = args.input or next((p for p in DEFAULT_INPUTS if p.exists()), None)
    if path is None or not path.exists():
        print(
            f"hopper-anomaly-nightly: no input snapshots found (looked for {DEFAULT_INPUTS}); skipping",
            file=sys.stderr,
        )
        return 0

    snapshots = load_snapshots(path)
    known = {p.name for p in args.write_dir.glob("ft-anomaly-*.md")}
    detector = ForwardTestAnomalyDetector()
    briefs = detector.emit_briefs(
        snapshots,
        known_keys=known,
        write_dir=None if args.dry_run else str(args.write_dir),
    )
    for name, _text in briefs:
        print(f"emitted {name}")
    if not briefs:
        print("hopper-anomaly-nightly: no new anomalies")
    if briefs and not args.dry_run:
        HopperLog().append("g5_nightly_scan", {"emitted": [n for n, _ in briefs], "input": str(path)})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
