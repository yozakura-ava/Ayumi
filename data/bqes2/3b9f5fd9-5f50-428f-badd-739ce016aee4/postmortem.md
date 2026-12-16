# Postmortem — card 3b9f5fd9-5f50-428f-badd-739ce016aee4 (ops, 2026-12-16)

card_id: 3b9f5fd9-5f50-428f-badd-739ce016aee4
lane: ops
agent: reina
kind: investigation / data refresh (no strategy code, no loop change)

## What was asked
Can the deep bar exports be refreshed past 2026-10-26, so the RSI loop's fresh holdout
window (opens 2026-10-28) exists at all?

## What was done
1. Read the producers: `scripts/factory/export_bars_csv.py` (:318 main, :353 duckdb read-only
   connect, :73 fetch_bars over the `bars` table, default DB `data/ayumi_market.duckdb` at :63)
   and `scripts/factory/export_h1_from_snapshot.py` (:44, :248 — snapshot + export).
   The engine's live writer holds the duckdb write lock, so an export reads a torn-guarded
   snapshot taken by `scripts/rsi_cycle_runner_stageb.py:396 snapshot_market_db`.
   VERDICT: a LOCAL source. No feed, credential or licence owned by Craig is needed.
2. Took a torn-guarded snapshot (sha256 98b2ca36bdecdb5858d0d19bd8fd444fb9f47f79a8f2a2a42c9b51713d2b8ff1,
   taken 2026-12-16T08:51:36Z, torn=false, checkpointed=true) and exported from it into NEW files
   under `data/exports/market_bars_deep/refresh-2026-12-16/`.
3. Verified every pre-existing export is byte-identical before and after (sha256 recorded in
   `holdout-export-refresh-2026-12-16.json`) and that no tracked file changed.

## Result
- XAUUSD M15: 11 099 rows, 2026-06-29 23:30 -> 2026-12-16 08:30, **3 209 bars from 2026-10-28**.
- XAUUSD H1: 13 327 rows, 2024-09-05 22:00 -> 2026-12-16 07:00, 785 bars from 2026-10-28.
- EURUSD / GBPUSD / USDJPY M15: 11 361 / 11 356 / 11 359 rows, last 2026-12-16 08:30,
  3 312 / 3 307 / 3 311 bars from 2026-10-28 — the breadth question is answered with facts.
- Old export last timestamps: XAUUSD_M15 2026-10-26 20:45, XAUUSD_H1 2026-10-26 20:00,
  EURUSD_M15 2026-07-10 20:45, GBPUSD_M15 2026-07-10 19:45, USDJPY_M15 2026-09-15 23:45.

## Caveat (not taken here, out of scope)
The refreshed M15 files carry ~11.0k bars from 2026-06-29, below the M15 bar-count admission
floor of 20 000 (`src/forex_bot/factory/templates/catalog.py:150`); the tracked export the runner
reads keeps the long IS history. Wiring the holdout in (a separate holdout CSV the runner reads,
or a merged tracked export — a tracked-file change needing approval) is a separate decision.
The loop, anchor manifest, ledger, roster and factory grids were not touched; no strategy ran.

## Data-folder rule
Add-only. Nothing under any `data/` folder was deleted, moved, cleaned or renamed, in any checkout.
