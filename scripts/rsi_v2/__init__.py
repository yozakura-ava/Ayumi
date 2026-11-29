"""RSI cycle v2 — B1 build (card 604bc6e7).

New module surface per the B1 manifest:
  artifacts         — RSI2-15 integrity: atomic writes, checksums, manifests,
                      quarantine + cell halt, resumable completion markers.
  b0_gate           — RSI2-3/AC8: replay honors the B0 coverage manifest;
                      only exactly-replayable cells replay; approximate/lost
                      never enter the TFT. Fail-closed when the gate input is
                      missing (recorded cycle-005 regression precedent is the
                      allowed exact-replayability proof for the 8 anchor cells).
  features          — RSI2-4/RSI2-16: per-trade entry-context features with
                      provenance flags (primary | fallback:<citation> | blocked).
  emission          — RSI2-1: durable per-trade records (entry/exit ts, side,
                      outcome_r, mfe, mae, cell identity) written under the
                      RSI2-15 integrity contract.
  replay            — deterministic, resumable per-cell replay runner.
  tft               — tft_trade_v1 builder: ingestion verifies integrity,
                      missingness policy (<80% cohort coverage excluded +
                      reported), provenance enforcement.
  contract          — the tft_trade_v1 read contract shared by both consumers
                      (mining job, filter lab); the B1 consumer-compatibility
                      exit gate pins this shape.
  anchor_regression — RSI2-10: the 8 recorded v1 baseline cells reproduce
                      0-tolerance (trade count, expectancy_r, profit_factor,
                      bars_used) under the v2 harness.

Design constraints honored here (card manifest §7):
  * the v1 runner (scripts/rsi_cycle_runner_stageb.py) is IMPORTED, never
    modified; every v2 aggregate is computed with the same expressions over
    the same objects so the anchor regression can match it exactly.
  * DuckDB access is copy-then-read ONLY (stageb.snapshot_market_db); the
    live writer is never opened.
  * fail-loud over silent fallback in every new path (RSI2-13).
"""
