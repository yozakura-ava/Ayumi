#!/usr/bin/env bash
# Card 6ff7e3e3 AC4: EXACT real run_fanout invocation on the two-row fixture
# grid (row tp_rr 1.5 / row none). Run from the repo root AFTER merge.
set -euo pipefail
CARD=6ff7e3e3-a77c-4663-983d-36d4d949be7e
EV="data/bqes2/$CARD"
mkdir -p "$EV/ac4-run/log"
.venv/bin/python scripts/factory/run_fanout.py \
  --grid "$EV/fixture_grid_two_rows.json" \
  --data-dir data/exports/market_bars_deep \
  --spread-stats /home/ava-agent/services/ayumi-engine/data/spreads/eurusd_spread_stats.json \
  --out-dir "$EV/ac4-run/out" \
  --no-tier0 2>&1 | tee "$EV/ac4-run/log/fanout.log"
