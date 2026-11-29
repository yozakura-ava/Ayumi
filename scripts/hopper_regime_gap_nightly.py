#!/usr/bin/env python3
"""hopper-regime-gap-nightly — G2 Regime-Gap Finder CLI (cron entry point).

Reads per-strategy regime profit-factor rows (JSON or JSONL: dicts with
``strategy``, ``regime``, ``pf``, ``trades``) and emits linted hopper briefs
for regime gaps (no strategy with PF > 1.2 over >= 30 trades). Dedupes
against existing ``docs/edges/regime-gap-*.md`` briefs so a cron run only
writes new briefs.

This script EMITS ONLY — it never promotes (hopper Wave-1 calibration mode;
auto-promote gate closed).

Usage (repo root, cron-suitable — exit 0 unless a real error):
    python scripts/hopper_regime_gap_nightly.py [--input PATH] [--write-dir DIR] [--dry-run]

Default input: data/regime_pf_rows.json|jsonl (override with --input).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

from forex_bot.hopper.generators.g2_regime_gap import RegimeGapFinder  # noqa: E402
from forex_bot.hopper.log import HopperLog  # noqa: E402

DEFAULT_INPUTS = [REPO / "data" / "regime_pf_rows.json", REPO / "data" / "regime_pf_rows.jsonl"]
DEFAULT_WRITE_DIR = REPO / "docs" / "edges"


def load_rows(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        return [json.loads(ln) for ln in text.splitlines() if ln.strip()]
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get("rows", [])
    return list(data)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", type=Path, help="JSON/JSONL file with regime PF rows")
    ap.add_argument("--write-dir", type=Path, default=DEFAULT_WRITE_DIR)
    ap.add_argument("--dry-run", action="store_true", help="report gaps without writing briefs")
    args = ap.parse_args()

    path = args.input or next((p for p in DEFAULT_INPUTS if p.exists()), None)
    if path is None or not path.exists():
        print(f"hopper-regime-gap-nightly: no input rows found (looked for {DEFAULT_INPUTS}); skipping", file=sys.stderr)
        return 0

    rows = load_rows(path)
    known = {p.name for p in args.write_dir.glob("regime-gap-*.md")}
    finder = RegimeGapFinder()
    briefs = finder.emit_briefs(
        rows,
        provenance=f"{path} (hopper-regime-gap-nightly)",
        known_slugs=known,
        write_dir=None if args.dry_run else str(args.write_dir),
    )
    for name, _text in briefs:
        print(f"emitted {name}")
    if not briefs:
        print("hopper-regime-gap-nightly: no new regime gaps")
    if briefs and not args.dry_run:
        HopperLog().append("g2_nightly_scan", {"emitted": [n for n, _ in briefs], "input": str(path)})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
