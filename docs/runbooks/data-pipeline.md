# Data Pipeline Runbook — Dukascopy Tick Data

> **Canonical source of truth for downloading, importing, and aggregating tick data.**
> The old CDN script (`download_dukascopy.py`) is DEPRECATED and deleted. Do not use it.
> Created: 2026-07-13

---

## Architecture

```
Dukascopy JForex SDK (Docker) → CSV files → import_ticks.py → DuckDB (ticks table) → aggregate_ticks_to_bars.py → DuckDB (bars table)
```

- **Harvester:** `tools/dukascopy-harvester/` — Java SDK in Docker, connects to Dukascopy demo account
- **Storage:** `data/ayumi_market.duckdb` (53GB) — ticks + bars + import_log tables
- **Import:** `scripts/import_ticks.py` — bulk CSV → DuckDB with dedup
- **Aggregation:** `scripts/aggregate_ticks_to_bars.py` — ticks → OHLCV bars

## Prerequisites

- Docker image `duka-harvester:latest` built (see `tools/dukascopy-harvester/Dockerfile`)
- Demo credentials in `tools/dukascopy-harvester/.env` (`DUKA_USER`, `DUKA_PASS`)
- JNLP URL: `https://www.dukascopy.com/client/demo/jclient/jforex.jnlp`

## Step 1: Harvest Tick Data

### Single symbol, single day (smoke test)

```bash
cd $AYUMI_ROOT/tools/dukascopy-harvester

docker run --rm \
  --env-file .env \
  -e INSTRUMENTS=GBPUSD \
  -e START_DATE=2024-06-03 \
  -e END_DATE=2024-06-04 \
  -e BATCH_DAYS=1 \
  -e RATE_LIMIT_RPS=2.5 \
  -e GET_TICKS_TIMEOUT_SEC=90 \
  -e GET_TICKS_MAX_RETRIES=3 \
  -e FALLBACK_TO_BARS=true \
  -v $(pwd)/output:/data/output \
  duka-harvester
```

### Production harvest (one symbol at a time, full range)

```bash
cd $AYUMI_ROOT/tools/dukascopy-harvester

docker run --rm \
  --env-file .env \
  -e INSTRUMENTS=USDJPY \
  -e START_DATE=2020-01-01 \
  -e END_DATE=2026-07-13 \
  -e BATCH_DAYS=1 \
  -e RATE_LIMIT_RPS=2.5 \
  -e GET_TICKS_TIMEOUT_SEC=90 \
  -e GET_TICKS_MAX_RETRIES=3 \
  -e FALLBACK_TO_BARS=true \
  -v $(pwd)/output:/data/output \
  duka-harvester
```

### Using the runner script (with retry + circuit breaker)

```bash
cd $AYUMI_ROOT/tools/dukascopy-harvester
nohup bash run_harvest.sh &
```

Edit `run_harvest.sh` to set `SYMBOLS`, `START_DATE`, `END_DATE` before running.

### JNLP URL Issues

The JNLP URL (`https://www.dukascopy.com/client/demo/jclient/jforex.jnlp`) is **intermittently 404**. This is a server-side issue — the URL works sometimes and 404s other times with no pattern.

**Self-healing tactics (already built into the harvester):**
1. `-Dhttp.agent=Java Web Start/17.0` JVM flag (baked into Dockerfile ENTRYPOINT) — fixes Cloudflare 404s caused by Java's default user-agent
2. Per-call `getTicks()` timeout (90s) with 3 retries
3. M1 bar fallback if tick fetch fails permanently (`FALLBACK_TO_BARS=true`)
4. Weekend skip (markets closed = no data)
5. Feed readiness polling before harvest
6. Runner-level exponential backoff (30s→480s) + 10-failure circuit breaker

**If JNLP is persistently 404:**
- Wait 5-10 minutes and retry — it comes back on its own
- Avoid running during market close/open transitions (21:00-22:00 UTC) and Saturdays
- The `run_harvest.sh` script handles this automatically with MAX_RETRIES=5

### Output Format

CSV files per pair per day in `output/`:
```
timestamp,instrument,bid,ask,bidVol,askVol
1717372800167,GBPUSD,1.27439,1.27448,0.90,0.90
```

Fallback files (when ticks unavailable) use `_M1.csv` suffix with OHLCV columns.

## Step 2: Import CSVs to DuckDB

```bash
cd $AYUMI_ROOT
source .venv/bin/activate

python3 scripts/import_ticks.py \
  --staging tools/dukascopy-harvester/output \
  --db-path data/ayumi_market.duckdb \
  --generate-bars \
  --timeframes M5,M15,H1,H4,D1
```

- Dedup-safe: `import_log` table tracks imported files
- Skips already-imported files automatically
- `--generate-bars` runs aggregation after import

## Step 3: Aggregate Ticks → Bars

If you need to re-aggregate without re-importing:

```bash
source .venv/bin/activate

# Aggregate all timeframes for a symbol
python3 scripts/aggregate_ticks_to_bars.py --symbol USDJPY

# Specific timeframes
python3 scripts/aggregate_ticks_to_bars.py --symbol USDJPY --timeframes M5,M15,H1,H4,D1

# Force re-aggregation (delete + rebuild)
python3 scripts/aggregate_ticks_to_bars.py --symbol USDJPY --force

# List what's already aggregated
python3 scripts/aggregate_ticks_to_bars.py --list
```

## Step 4: Validate Data

```bash
source .venv/bin/activate
python3 scripts/health_check_tick_pipeline.py

# Per-symbol QA
python3 scripts/qa_market_data.py --pair USDJPY
```

## DuckDB Schema

```sql
-- Ticks table (source of truth)
ticks: timestamp_ms BIGINT, symbol VARCHAR, bid DOUBLE, ask DOUBLE, bid_vol DOUBLE, ask_vol DOUBLE

-- Bars table (pre-materialized OHLCV)
bars: symbol VARCHAR, timeframe VARCHAR, timestamp_utc BIGINT, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume BIGINT, spread_pips DOUBLE

-- Import audit trail
import_log: filename VARCHAR (PK), symbol VARCHAR, row_count BIGINT, imported_at VARCHAR
```

## Background Harvest Plan

For long-running harvests (e.g., USDJPY 2020-2026 = ~79 months):

1. Use `run_harvest.sh` with `nohup` — it has retry logic, circuit breaker, and progress tracking
2. Run ONE symbol at a time to avoid rate limiting
3. Set `RATE_LIMIT_RPS=2.5` (under the 3 req/s ceiling)
4. Monitor progress: `tail -f tools/dukascopy-harvester/harvest_log.txt`
5. After harvest completes, run import_ticks.py to load into DuckDB
6. The harvester is resume-safe — re-running skips already-downloaded days

## Current Data State (2026-07-13)

| Symbol  | CSV Files | DuckDB Ticks | DuckDB Bars Coverage          | Status |
|---------|-----------|-------------|-------------------------------|--------|
| EURUSD  | 1,080     | 112M        | M5/M15/H1 (2020-01 → 2026-07) | ✅ Complete |
| GBPUSD  | 1,374     | Importing   | M1-M30/H1/H4/D1 (2020-01 → 2026-07) | ⏳ Importing 1367 unimported CSVs |
| XAUUSD  | 801       | 199M        | M5/M15/H1 (2022-01 → 2026-07) | ✅ Complete (7 CSVs importing) |
| USDJPY  | 1 (test)  | 0           | ❌ NOT HARVESTED              | 🔴 Smoke test only — flat M1 bars, not real tick data. No harvester running. Needs full harvest run. |

**Note:** GBPUSD had 1374 CSVs harvested but only 7 were imported into DuckDB prior to Jul 13. The import is running now. Always check `import_log` table counts vs CSV file counts to verify data is fully loaded.

**USDJPY status (Jul 13):** Docker harvester produced 1 smoke-test file (`USDJPY_20240608_M1.csv`) containing 1,442 M1 bars with flat OHLC (same open/high/low/close on every bar, volume=0). This is demo account M1 bar data, not real tick data. The harvester is not currently running. Needs a fresh harvest attempt with proper tick data configuration.

**GBPUSD import status (Jul 13):** 1,374 CSVs exist in `tools/dukascopy-harvester/output/` but most have NOT been imported to DuckDB yet. Run `scripts/import_ticks.py` to load them.

### Verifying import status
```bash
source .venv/bin/activate
python3 -c "
import duckdb
con = duckdb.connect('data/ayumi_market.duckdb', read_only=True)
for sym in ['EURUSD', 'GBPUSD', 'USDJPY', 'XAUUSD']:
    ticks = con.execute('SELECT COUNT(*) FROM ticks WHERE symbol = ?', [sym]).fetchone()[0]
    files = con.execute('SELECT COUNT(DISTINCT filename) FROM import_log WHERE symbol = ?', [sym]).fetchone()[0]
    print(f'{sym}: {files} files imported, {ticks:,} ticks')
con.close()
"
```

## Price Scales

| Pair    | Scale   | Notes                        |
|---------|---------|------------------------------|
| EURUSD  | 100,000 | 5-digit quote                |
| GBPUSD  | 100,000 | 5-digit quote                |
| USDJPY  | 1,000   | 3-digit JPY pair             |
| XAUUSD  | 1,000   | 3-digit gold                 |

## Broker-Bar Daily Updater (market_bars, card 2b270de6)

> **Post-migration (2026-11):** runs on **primary-host** (xeon retired); engine
> surface is DuckDB at `data/ayumi_market.duckdb` until the store cutover. See
> `docs/infra/primary-host-environment-2026-11.md`.

Automated refresh of the `market_bars` TimescaleDB hypertable. Broker bars
only (cTrader); **Dukascopy is NOT used for bar refresh** — it is reserved for
tick data.

```bash
# Manual run (also what the cron entry executes)
cd $AYUMI_ROOT && source .venv/bin/activate
python scripts/update_market_bars.py                  # update + freshness gate + CSV export
python scripts/update_market_bars.py --gate-only      # freshness check + export only
```

- **Idempotent:** PK `(symbol,timeframe,broker,open_time)`, `ON CONFLICT DO NOTHING`
  (same ingestion path as `scripts/backfill_bars_to_timescaledb.py`).
- **Freshness gate:** after every run, `max(open_time)` per symbol/timeframe
  must be within 48h. Breach ⇒ fail-loud JSONL alert appended to
  `data/ops/market_bars_freshness_alerts.jsonl` (ops-alert contract, card
  88295aa0 lineage) and exit code 2 (cron captures via log; alert file is the
  consumer surface).
- **Scheduling:** `/etc/cron.d/ayumi-market-bars-updater`, daily 06:10 Toronto.
- **Node delivery (decision, card 2b270de6 council amendment):** direct
  TimescaleDB access from ava-worker-local is NOT assumed (no phase-0
  reachability evidence exists). Each run exports the last 7 days per
  symbol/timeframe to `data/exports/market_bars/<SYMBOL>_<TF>_recent.csv`
  (atomic tmp+rename). The worker node consumes these files over the tailnet
  via `file.fetch` from this host; phase 2 wires the node-side fetch job.
- **Deep-history fallback (manual Dukascopy patch):** if broker history has a
  hole deeper than the cTrader window, patch it manually with the Dukascopy
  tick harvester (section above: `tools/dukascopy-harvester/`) — harvest ticks,
  `aggregate_ticks_to_bars.py`, then import the resulting bars into
  `market_bars`. Manual/one-off only; never scheduled refresh.

## XAUUSD Spread Sampler (card d6748b27)

Daily one-shot spot-quote sampler feeding the ONE source-of-truth spread
sample table for BOTH the SpreadGate thresholds and (eventually) the cost
model (council requirement; cost-model reconciliation lands with sprint
phase 0a/3). READ-ONLY: subscribes spot for XAUUSD on the same cTrader Open
API app the bar updater uses; places no orders.

```bash
# Manual run (also what the cron entry executes)
cd $AYUMI_ROOT && .venv/bin/python scripts/sample_spreads.py
```

- **Output:** `data/spreads/xauusd_spread_samples.jsonl` — one JSONL row per
  run: `ts_utc, symbol, bid, ask, spread_price, spread_pips, pip_size,
  digits, timeframes (M1/M5/M15/M30/H1 context tag), source, account_id,
  status (ok|no_quote)`. Plus a recomputed
  `data/spreads/xauusd_spread_stats.json` (per-TF p50/p90/p99/max/mean,
  atomic tmp+rename). Weekend runs record `no_quote` rows and exit 0; API
  errors append fail-loud alerts to `data/ops/spread_sampler_alerts.jsonl`
  and exit 1.
- **Scheduling:** `/etc/cron.d/ayumi-spread-sampler`, daily 06:25 host-UTC
  (host tz is Etc/UTC — 02:25 Toronto; piggybacks the 06:10 market_bars
  updater window, same <user> + .venv pattern).
- **PROVISIONAL gate thresholds:** SpreadGate per-TF bootstrap in
  `src/forex_bot/confidence/gates.py` (`PROVISIONAL_SYMBOL_TF_SPREADS`,
  XAUUSD M1–H1 = 3.0 pips), set from the observed 2.5-pip live profile
  (phase-4 candidate cycle: the 2.0 default blocked 43/43 signals).
  Resolution order: per-symbol > symbol:timeframe > default, so RiskGuard's
  per-symbol ceilings (XAUUSD 30.0) are untouched. After >=1 week of
  samples: recompute p90-based thresholds from
  `data/spreads/xauusd_spread_stats.json`, then reconcile gate + cost model
  (sprint phase 0a/3).

