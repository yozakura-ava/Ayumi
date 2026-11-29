# Worker-Node Heavy-Job Runner Runbook (ava-worker-local)

**Created:** 2026-10-26 (sprint 2026-10-26-ayumi-running-state, phase 0, card 7c3e72bd)
**Scope:** Running CPU-heavy Ayumi jobs (backtests, ML, tournaments) on the paired worker node so the primary-host host stays responsive (xeon retired 2026-11; operations live on primary-host — see `docs/infra/primary-host-environment-2026-11.md`).
**Related:** `node-worker-ops.md` (older ava-worker *container* ops + fork-branch file-transfer recipe), `data-pipeline.md`.

## 1. Node exec pattern

OpenClaw paired-node exec — no SSH needed:

```
exec({ node: "ava-worker-local", command: "<cmd>", workdir: "/home/<user>/projects/Ayumi" })
```

- Node host runs as `root`, Ubuntu, Python 3.12.3, 8 CPU / 42GB RAM / ~491GB disk free. NO GPU visible (`nvidia-smi` absent on this host view).
- Ayumi repo on the node: **`/home/<user>/projects/Ayumi`** — the filesystems are SEPARATE (marker-tested 3x, both directions, timestamped markers, 2026-10-26; an earlier draft wrongly claimed a shared checkout). Gateway-created files are NOT visible from the node. Delivery pattern (validated 2026-10-26, card 51bed13f): node runs `git clone --depth 1 https://github.com/yozakura-ava/Ayumi.git` (read-only origin fetch; the node HAS tailnet internet access) for repo code, then out-of-branch files (drivers, CSV exports) are transferred gateway→node by chunked gzip+base64 writes (md5-verified both sides) — `file_write`/`file_fetch` are policy-limited on this pairing. Do NOT trust the stale phase-0 copy at `/home/<user>/ayumi-worker/ayumi` (non-git, layout drift `src/forex-bot`). Re-verify with `hostname` (node reports `2d62682c58e2`) if the pairing topology changes.
- **Repo sync/refresh (code only):** the checkout already excludes heavy data from git (data/ untracked; tick_vault_data/, worktrees/, .venv/, logs/, reports/ not synced). Refresh = `git -C /home/<user>/projects/Ayumi fetch origin && git merge --ff-only origin/main` (NO pushes to remotes; never a full duckdb/data copy — market_bars travels via the card 2b270de6 delivery path).
- Venv: **`/home/<user>/projects/Ayumi/.venv`** (Python 3.12.3). Core deps healthy (pandas 2.3.3, cTrader connect verified); `pip check` reports PRE-EXISTING pin conflicts (protobuf 7.36.2 vs ctrader-open-api pin 3.20.1, Twisted 24.3 vs ctrader-fix 21.7.0, curl_cffi, tables) — do NOT re-pin casually; the live bot runs against these.
- **src-layout import pattern (REQUIRED):**
  ```
  PYTHONPATH=/home/<user>/projects/Ayumi/src /home/<user>/projects/Ayumi/.venv/bin/python -c "import forex_bot"
  ```
  Bare `import forex_bot` fails without the PYTHONPATH (src-layout). Always pin interpreter + PYTHONPATH in the recorded command.
- **Demo-wiring module chain (card b7c57464, 2026-11-02):**
  `forex_bot.run_wave5_paper_demo` imports repo-local top-level packages
  (`adapters`, `strategies`) that resolve ONLY with `src/forex_bot` on sys.path
  as well. Migrations must verify the FULL chain, not just `import forex_bot`:
  ```
  PYTHONPATH=/home/<user>/projects/Ayumi/src:/home/<user>/projects/Ayumi/src/forex_bot \
  /home/<user>/projects/Ayumi/.venv/bin/python -m forex_bot.run_wave5_paper_demo --dry-run
  ```
  (The module now self-heals by inserting its own directory into sys.path, so
  `PYTHONPATH=<repo>/src` alone suffices post-fix; still pin the dual path in
  recorded migration checks — defense in depth. This exact gap failed
  h1-remainder-wave3 at stage demo_wiring rc=1 on 2026-11-02.)
- Long CPU jobs: launch detached (`nohup setsid ... &`), judge progress by output/scorecard files + `ps`, never by buffered logs (see node-worker-ops.md).

## 2. Artifact retrieval (node → server)

### 2a. market_bars delivery for backtests (card 96f2c700 pattern, validated 2026-10-26)

Backtests on the node run from CSV exports of market_bars (canonical source),
NO TimescaleDB access needed:

1. **Export (server-side, or any host with DB creds):**
   `python scripts/validate_backtest_market_bars.py --export-only --symbol XAUUSD --periods H1,M15`
   writes full-history `data/exports/market_bars/<SYM>_<TF>_full.csv` (legacy
   CSV column format, consumed directly by `CsvDataLoader`). The daily 7-day
   `*_recent.csv` exports from `scripts/update_market_bars.py` (card
   2b270de6) are for freshness monitoring, not backtests.
2. **Consume (node):** the filesystems are SEPARATE — gateway-created files
   are NOT visible from the node and vice-versa (marker test 2026-10-26,
   card 96f2c700, both directions; an earlier draft wrongly claimed shared
   storage). Deliver the CSVs to the node with OpenClaw `file_write` and
   retrieve artifacts with `file_fetch` (repo-relative paths below); the
   loader contract is unchanged.
3. **Validate (node, CPU-only, cpu_guard wrapped):**
   ```
   PYTHONPATH=<repo>/src/forex_bot:<repo>/scripts \
   bash scripts/cpu_guard.sh tsubaki -- <repo>/.venv/bin/python \
     scripts/validate_backtest_market_bars.py --symbol XAUUSD --periods H1,M15 --wf-windows 5
   ```
   Runs: data-integrity gate (weekend/session-break/holiday-aware; fails on
   any unexplained hole >4 consecutive opens) → full SRMR+ walk-forward →
   loader-regression reconciliation (EXACT trade-count reproduction vs
   `reports/srmr-wf-revalidation-2026-09-07`; Sharpe is NOT comparable across
   engine versions — formula migrated in card 2bd35527). JSON report →
   `data/exports/market_bars/validation_<sym>_<tfs>.json`; exit 0 = PASS.

Known data facts (2026-10-26): market_bars XAUUSD depth is H1 5,020 bars
(2025-12-18→), M15 15,082 (2026-03-08→), M30 10,041 (2025-12-18→) — the
94,567-bar H1 figure from phase 0 was the BROKER's available history, not
what is stored. The stale legacy CSVs (`data/forex/historical/*`) end
2025-12-31 (H1/H4) / 2026-07-13 (M15) and are a DIFFERENT feed (bar-level
parity vs market_bars ≈ 0 matched) — CSV-retirement follow-up card filed.

### 2b. Fork-branch pattern (legacy)

The node container/host **cannot reach the server's TimescaleDB** (see §4), and OpenClaw `file_fetch` size caps make big payloads crawl through model context. Use the **fork-branch pattern** (full recipe in `node-worker-ops.md`):

1. Node: write result to `data/` (parquet/CSV), commit on a temp branch, push to `yozakura-ava/Ayumi` (`refs/heads/data/<name>`).
2. Server: `git fetch origin data/<name>`, extract the blob, then **delete the temp branch**.
3. For small text artifacts (<16MB) OpenClaw `file_fetch`/`file_write` also works.

## 3. GPU-request protocol (HARD RULE)

- **Default is CPU-only.** Never start GPU work on the node without Owner's explicit approval **at the time of use, every time**.
- To request: ask Owner in-session with the exact job, expected GPU-hours, and why CPU is insufficient. Record the approval in the job's postmortem/comment.
- Current node exec view exposes no NVIDIA GPU; GPU work would go through the container path described in `node-worker-ops.md` (zombie-CUDA caveats apply).

## 4. Known constraints (measured 2026-10-26, phase 0)

| Check | Result |
|---|---|
| Node exec no-op smoke | PASSED 2026-10-26 17:20 UTC (host 2d62682c58e2) — pre-card, recorded in sprint plan |
| Repo + venv present | YES — `/home/<user>/projects/Ayumi` + `.venv`, tip 0fc80e9b |
| `import forex_bot` (pinned) | OK via PYTHONPATH=/…/src + .venv/bin/python |
| `forex_bot.run_wave5_paper_demo --dry-run` (demo-wiring chain) | OK 2026-11-02 (card b7c57464) via dual PYTHONPATH=/…/src:/…/src/forex_bot, or src-only post module sys.path self-heal. Migration gap lesson: the src-only `import forex_bot` check alone missed this chain (h1-remainder-wave3 demo_wiring rc=1) |
| cTrader XAUUSD history depth (broker ingestion path, read-only probe) | **Earliest H1 bar = 2010-10-01T00:00:00Z** (epoch ms 1285891200000); 94,567 H1 bars fetched in probe. Phase 2 walk-forward windows must fit inside ~16.0y measured depth (M15/M1 will be shallower — probe per period if needed) |
| TimescaleDB from node | **UNREACHABLE** — TCP to server.tailf97d51.ts.net:5432 refused from node. DB is network-isolated. |
| GPU | No nvidia-smi on host exec path |

## 5. Phase-2 fan-out night runs (card 323564c1, sprint 2026-10-26 strategy-production)

The wave-1 fan-out (template grid → cost-aware walk-forward → confidence scoring)
runs ON THE NODE from the node checkout:

- **Data (deep history, delivered 2026-10-26 by card a0165343, md5-verified via
  tmpfiles shuttle):** `data/exports/market_bars/XAUUSD_{H1,M15,M5}_full.csv`
  — H1 15,003 bars (md5 4ca541a3…), M15 50,010 (53109d83…), M5 150,030
  (fe6bfa6e…).  These are the walk-backtest inputs (AC2); the daily
  `*_recent.csv` 7-day exports are freshness monitors, not wave inputs.
- **Spread source of truth (ONE table):** `data/spreads/xauusd_spread_stats.json`
  (untracked sampler output — copy to the node alongside the sync).  The runner
  derives `effective = max(per-TF p90, PROVISIONAL_SYMBOL_TF_SPREADS floor)` and
  feeds BOTH the SpreadGate context and the cost model from that one value.
- **Freeze-before-run:** the runner writes `run_config.json` (OOS holdout = last
  20% of bars per TF, frozen extents + md5s, WF geometry, spread rule, fill-model
  config) BEFORE the first candidate; resume runs validate the frozen inputs and
  abort fail-loud on drift (stats-file md5 is informational — the daily sampler
  may tick mid-wave; the derived effective values are what stay frozen).
- **Launch (detached, survives session teardown — systemd-run preferred per the
  node-detached-longrun skill):**
  ```
  cd /home/<user>/projects/Ayumi && systemd-run --unit=fanout-wave1 --collect \
    env PYTHONPATH=/home/<user>/projects/Ayumi/src \
    /home/<user>/projects/Ayumi/.venv/bin/python \
    scripts/factory/run_fanout.py --out-dir data/bqes2/2026-10-26-strategy-production/candidates
  ```
  Resume = re-run the same command (finished candidates are skipped).
- **Artifacts:** one `<candidate_id>.json` per candidate + `run_config.json` +
  `../run_summary.json` under `data/bqes2/2026-10-26-strategy-production/` ON THE
  NODE; mirrored to the gateway workspace for review (filesystems are separate —
  node-side paths are the execution-location proof).
- **Pilot gate:** `--pilot 5` runs five candidates spanning all TFs and reports a
  per-TF wall-clock projection; the full wave proceeds only if the projection fits
  the two-night budget (16h).

**Consequence (handed to card 2b270de6):** market_bars delivery to the node cannot be direct DB access. Decide + implement a file-based export path (e.g. parquet/duckdb snapshot produced server-side by the data updater, delivered via the §2 fork-branch pattern).
