#!/usr/bin/env python3
"""Emit the wave-7 HTF-alignment batch grid (card 48006252).

Deterministic pure-product grid over the two wave-7 families
(kz-adx-htf, dc-rsi-htf) on XAUUSD M15; run_fanout-compatible output.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_REPO_ROOT / "src" / "forex_bot"), str(_REPO_ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from forex_bot.factory.templates.catalog_wave7 import build_wave7_catalog

DEFAULT_OUT = _REPO_ROOT / "data" / "hopper-queue" / "grids" / (
    "htf_alignment_xauusd_m15_seed20261119_grid.json"
)


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT
    catalog = build_wave7_catalog()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(catalog, indent=1) + "\n")
    tmp.replace(out)
    print(f"emitted {len(catalog['candidates'])} candidates -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
