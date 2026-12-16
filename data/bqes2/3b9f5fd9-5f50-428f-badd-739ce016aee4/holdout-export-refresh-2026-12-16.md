# Holdout export refresh — card 3b9f5fd9 (ops, 2026-12-16)

## Question
Can the deep bar exports be refreshed past 2026-10-26 so the RSI loop's fresh holdout window (opens 2026-10-28) exists at all?

## Answer: yes — local source, no Craig needed
The exports under `data/exports/market_bars_deep/` are produced by
`scripts/factory/export_bars_csv.py` (main() at :318, `duckdb.connect(..., read_only=True)` at :353,
`fetch_bars()` at :73 reading `FROM bars WHERE symbol=? AND timeframe=?`, default DB
`data/ayumi_market.duckdb` at :63). The engine's live writer holds the duckdb write lock, so a
correct export reads a torn-guarded snapshot taken by
`scripts/rsi_cycle_runner_stageb.py:396 snapshot_market_db` (db+wal plain copy, WAL-replayed,
CHECKPOINTed) — the same pattern `scripts/factory/export_h1_from_snapshot.py:44,:248` uses.

This is a **local source**: the repo-local gateway duckdb the engine itself writes. No external
feed, no broker pull, no vendor cache, no credential or licence owned by Craig.

## Refresh performed (add-only)
Snapshot: `/tmp/l-snapshot-2026-12-16/ayumi_market.duckdb`,
sha256 `98b2ca36bdecdb5858d0d19bd8fd444fb9f47f79a8f2a2a42c9b51713d2b8ff1`, taken
2026-12-16T08:51:36Z, torn=false, checkpointed=true.

New files under `data/exports/market_bars_deep/refresh-2026-12-16/` (plus their `*_atr_summary.json`):

| file | rows | first | last | rows from 2026-10-28 |
|---|---|---|---|---|
| XAUUSD_M15_full.csv | 11099 | 2026-06-29 23:30 | 2026-12-16 08:30 | 3209 |
| XAUUSD_H1_full.csv | 13327 | 2024-09-05 22:00 | 2026-12-16 07:00 | 785 |
| EURUSD_M15_full.csv | 11361 | 2026-06-30 08:45 | 2026-12-16 08:30 | 3312 |
| GBPUSD_M15_full.csv | 11356 | 2026-06-30 08:45 | 2026-12-16 08:30 | 3307 |
| USDJPY_M15_full.csv | 11359 | 2026-06-30 08:45 | 2026-12-16 08:30 | 3311 |

Existing tracked exports are byte-identical before and after (sha256 in the sibling JSON record).
Nothing under any `data/` folder was deleted, moved, cleaned or renamed.

## Other symbols' export last timestamps (before refresh)
EURUSD_M15 2026-07-10 20:45 · GBPUSD_M15 2026-07-10 19:45 · USDJPY_M15 2026-09-15 23:45 ·
XAUUSD_H1 2026-10-26 20:00 (XAUUSD_M15 2026-10-26 20:45).

## Caveat / next decision (not taken here)
The refreshed M15 files are ~11.0k bars and start 2026-06-29 — below the M15 bar-count admission
floor of 20 000 (`src/forex_bot/factory/templates/catalog.py:150`), while the tracked export the
runner reads carries the long IS history. The holdout window itself is fully covered. Wiring it
in (a separate holdout CSV the runner reads, or a merged tracked export — a tracked-file change)
is a separate decision. The loop, anchor manifest, ledger, roster and factory grids were not
touched, and no strategy was run.
