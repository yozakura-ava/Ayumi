# Tournament & Strategy Testing Runbook

> **Last updated:** 2026-11-17 (card 74760935: smoke window re-baseline + schema adapter + env propagation)
> **Owner:** Ava (orchestration) + Tsubaki (harness builds)
> **Scope:** Tournament harness operation, strategy registration/testing lifecycle, and the operational lessons landed 2026-09-21.
> **Companion skills:** `ayumi-tournament-run` (workspace skill — canonical run procedure, read it first), `pre-build-checklist` for harness changes.

---

## Quick Reference

| Action | Command (on node `ava-worker-local`, repo `/opt/ayumi-tournament/ayumi`) |
|--------|--------|
| Smoke test | `.venv/bin/python scripts/run_tournament.py --smoke --verbose` (pass marker `TOURNAMENT_OK rows≥1`; defaults to XAUUSD H1 2026-09-01..2026-11-01 — re-baselined by card 74760935 to the data-present slice of the current writer-schema DB; the pre-rebuild 2024-01-01..2024-03-01 pin has 0 bars there and was a guaranteed empty-window exit 1. 0-signal strategies skip-and-continue, silent-empty scorecard exits loud. Node venv path per setup: `/opt/ayumi-tournament/venv-gpu/bin/python` (absolute) |
| Check bar coverage | DuckDB query: `select symbol, timeframe, count(*), min(timestamp_utc), max(timestamp_utc) from bars group by 1,2` |
| Full run (detached) | `setsid nohup .venv/bin/python scripts/run_tournament.py --symbol EURUSD --timeframe H1 --window 2020-01-15:2026-07-01 --output data/tournament/scorecard_<SYM>_H1_<tag>.json > data/tournament/run_<tag>.log 2>&1 < /dev/null &` |
| Verify completion | Scorecard JSON exists **and parses** — never judge by exit code or log tail (stdout is buffered) |
| Check a live run | `ps aux \| grep run_tournament` + `tail` the progress lines (`progress strategy=... bars_processed=...`) |

**All runs execute on the node (`host=node`, `node=ava-worker-local`), never the gateway host.**

## Strategy Lifecycle

1. **Write** the strategy under `src/forex_bot/strategies/` — constructor may take `config=` or not; `initialize()` is optional.
2. **Register** in `STRATEGY_CLASS_MAP` (`src/tournament/harness.py`). The adapter (`_build_strategy_instance`) introspects constructors via `inspect.signature` and guards `initialize`/`shutdown` with `hasattr` — so interface mismatches can no longer silently skip strategies (see Findings #1).
3. **Smoke** on a short EURUSD window; then full-window tournament run. Zero signals on a *full* window = harness/window bug, not "no edge" — investigate before believing rankings.
4. **Sweep** (planned, card `48243dbc`): parameter grids ranked by robustness (median/worst-quartile return, % FTMO-passing cells) with sweep/holdout window split — never crown a single default-config winner.
5. **Promote** only strategies that survive cost-realistic evaluation (FTMO costs are a precondition: spread + 2× slippage + commission, position sized off SL distance).

## Findings (2026-09-21 — all verified)

1. **Silent strategy skips (fixed, `9e9aaf30`).** 12 of 17 registered strategies were silently skipped with interface errors (`TypeError: config kwarg`, `AttributeError: initialize`). Fix: adapter-layer signature introspection. Lesson: **every registry entry must complete a signal pass at registration time**, not be discovered skipped three weeks later.
2. **O(N²) harness hot path (fixed, `b1bb93e8`).** The bottleneck was *harness-side*: `MarketState(bars=list(bars_window))` copied the full bar history every bar (~312M element-copies on 25k bars). Fix is one line (no copy); strategies never mutate `state.bars` (grep-verified, Rin independently confirmed). 17-strategy full window: 4–10h → **~40 min**. An incremental indicator-cache module exists (`src/tournament/indicator_cache.py`) but is deliberately **unwired** — it failed the equivalence gate (strategies use subtly different RSI variants; caching would silently drift results). Do not wire it without a per-strategy equivalence proof.
3. **Result-equivalence gate (now standard).** Any performance refactor must prove SHA-256 signal fingerprints match bar-by-bar on a fixed window before/after. Applied and enforced on both fixes above.
4. **GPU is not a tournament accelerator (card `751e8f3f`, memo `docs/infra/gpu-trial-2026-09-21.md`).** The workload is tiny per-bar Python ops; kernel-launch + transfer overhead dominate (~110× slower RSI walk on GPU). GPU venv `/opt/ayumi-tournament/venv-gpu` (cupy-cuda13x 14.2.0) is retained for bootstrap CIs ≥10⁵ resamples and bulk elementwise ≥10⁷ — i.e., the parameter sweep, not the tournament loop.
5. **Duplicate-run clobber hazard.** Two processes racing the same `--output` silently clobber. Always `ps`-check before relaunching; kill the old PID first.
6. **USDJPY H1 data is smoke-sized** (~120 bars) — never use for real runs. A USDJPY smoke historically tripped the fail-loud `TournamentNoSignals` guard; RESOLVED by card 82d33f73 (2026-11-10 verified): `--smoke` defaults to XAUUSD H1 and 0-signal strategies skip-and-continue instead of killing the run. Don't hand-run smoke against USDJPY — too short for SRMR+ warm-up by design. Card 74760935 (2026-11-17) re-baselined the smoke window to 2026-09-01..2026-11-01: the 2024 pin had 0 bars in the rebuilt post-8254eefb DB.
7. **Costs are a precondition.** Cost-free scorecards are comparison columns only; no strategy counts as "surviving" without FTMO-realistic costs.
8. **Reader schema adapter (card 74760935).** The live writer DB's `bars` table (post 8254eefb) has NO `spread_pips` column; the legacy `.bak` artifact does. `load_bars_for_window` now accepts BOTH: legacy → per-bar column values as-is; current → `spread_pips` synthesized from the Liora venue spread table (`forex_bot.factory.spread_costs` — same source the factory cost path uses; unknown symbols fail loud, never an invented spread). Provenance lands in `df.attrs["spread_pips_source"]` and the scorecard's `harness_meta.spread_pips_source`.
9. **NEVER point the harness at the live data-engine DB.** Snapshot first: `cp data/ayumi_market.duckdb* /tmp/<tag>/` (`.duckdb` + `.wal` together), record `sha256sum` of both files in the run's evidence file, run with `AYUMI_DUCKDB_PATH=/tmp/<tag>/ayumi_market.duckdb`. Reference evidence: `data/build-provenance/74760935-schema-adapter-evidence.txt`.

## Current baseline (for comparisons)

- **EURUSD H1 2020-01-15→2026-07-01, pre-adapter-fix (5 strategies, 2026-09-16/21):** dual_tf_squeeze_pro +7.9% (15.6% DD, fails), rsi_threshold +4.5% (4.9% DD, 0 breaches — only FTMO-shaped result), bb_rsi_reversion +1.8%, donchian_atr_trend_v2 −13.5%, srmr_plus −23.9%. GBPUSD (Sep 16): both original strategies negative.
- **Full-roster scorecard:** `data/tournament/scorecard_EURUSD_H1_full_all17.json` (post-precompute relaunch; verify on node).

## Local execution on primary-host — capped (card 980a0289, 2026-11-17)

The ava-worker-local node is **owner-disabled (Owner, 2026-11-16)**; the node-era runtime (`/opt/ayumi-tournament/*`, venv-gpu, 2022→2026 DuckDB) lives inside that disabled container and is unreachable. Tournaments now run **locally on primary-host**, inside a user-level cap slice. This section supersedes the env-doc row "CPU-heavy jobs → ava-worker-local node" for tournaments.

**Runtime layout** (`/home/<user>/projects/ayumi-tournament/`):

- `ayumi/` — fresh clone of canonical main (`git@github-yozakura:yozakura-ava/Ayumi.git`); `git pull` after merges land.
- `venv-cpu/` — CPU venv (Python 3.14, repo `requirements.txt` minus `hmmlearn>=0.3.1` — no py3.14 headers on the host and zero tournament-surface imports, see proof R1; no GPU assumption on this host).
- `data/ayumi_market.duckdb` — tournament-local bar DB, built from the deepest local exports (`data/exports/market_bars_deep/*_full.csv` in the primary clone): XAUUSD H1 2024-04-08→2026-10-26 (15,003 bars), XAUUSD M5/M15 2024-09→2026-10, EURUSD/GBPUSD/USDJPY M15 2020-01→2026-07/09, M5 2025-08→2026-07. Rebuild: `ayumi/scripts/migrate_csv_to_duckdb.py --db data/ayumi_market.duckdb --csv-dir csv-staging`. NEVER open the live engine DB `~/projects/Ayumi/data/ayumi_market.duckdb` — `ayumi-engine.service` holds its write lock (soak); for a fresh read use the snapshot+WAL-replay copy method (card db43689f, `scripts/backup_duckdb_nightly.py`).

**Cap slice (Owner envelope, standing — implement verbatim, user-level only, NO elevated units / host config changes):** `~/.config/systemd/user/ayumi-tournament.slice` — `CPUQuota=800%` (≤8 of 16 cores), `MemoryMax=16G`, `MemorySwapMax=0`. Start once with `systemctl --user start ayumi-tournament.slice`; inspect with `systemctl --user show ayumi-tournament.slice -p CPUQuotaPerSecUSec -p MemoryMax -p MemorySwapMax`.

**Runner (always through the wrapper — it refuses, loudly, to run without the slice):**

```bash
cd ~/projects/ayumi-tournament/ayumi
# AYUMI_DISABLE_DB_PERSIST=1 is the documented stats-persistence opt-out
# (stats_persistence.py): <user> has no readable AYUMI_DATABASE_URL
# (/etc/credstore is root-only) until the stats-store lane wires one —
# without it the runner fail-louds at persistence, by design.
AYUMI_DISABLE_DB_PERSIST=1 AYUMI_DUCKDB_PATH=~/projects/ayumi-tournament/data/ayumi_market.duckdb \
  scripts/run_tournament_capped.sh --symbol XAUUSD --timeframe H1 \
  --window 2024-05-01:2024-07-01 --strategies srmr_plus
# expect: TOURNAMENT_OK rows=1  (wrapper prints AYUMI_TOURNAMENT_SCOPE=<unit>.scope
# for the cgroup readback under /sys/fs/cgroup/.../<slice>/<scope>/)
```

**Window note:** the historical validation window `2022-02-01:2022-04-01` was valid against the node DB (2022-01→2026-07) and is **not** locally reconstructible — no **XAUUSD** 2022 bars exist outside the disabled container (verified 2026-11-17: XAUUSD coverage starts 2024-04 in every local source — live engine DB 2026-06→, `forex/historical` 2026-06→, deep exports 2024-04→; the majors EURUSD/GBPUSD M15 DO span 2022, so non-XAUUSD windows are unaffected). Use the 2024 window above until deep history lands (options: XeonAva file-drop from the worker-era DB/CSVs, Dukascopy harvest re-run after fixing the stale `$AYUMI_ROOT` OUTPUT_DIR bug, cTrader downloads pending OAuth, or the PG16 central store). Fail-loud partial-skip smoke guard: card e4e9ffb8, **merged to main** (fix 6a4107e8, merge 97751fd4) — lands in `~/projects/ayumi-tournament/ayumi` on the next `git pull`; do not duplicate it.

**cpu_guard coexistence:** cpu_guard caps *builds* at ≤2 CPU; the tournament slice is a **separate, owner-approved envelope (800%)** by ruling. Do not "fix" either to match the other.

## Ops notes

- Node repo tracks `origin/main` (yozakura-ava fork) — pull before any run after a merge lands. (Node lane disabled 2026-11-16; local equivalent: `git -C ~/projects/ayumi-tournament/ayumi pull` before a run after a merge lands.)
- Push from the gateway checkout uses the `id_ed25519_github` deploy key (`GIT_SSH_COMMAND="ssh -i ~/.ssh/id_ed25519_github -o IdentitiesOnly=yes"`); default `github.com` key lacks rights.
- Tournament scorecards live in `data/tournament/` on the node; logs are write-buffered — trust `ps` + scorecard files, never log tails.

## Builder-shell env propagation (card 74760935)

Every `run_tournament.py` run ends with a fail-loud stats-persistence step (`tournament.stats_persistence.persist_scorecard`). Its credential resolution order:

1. `$AYUMI_DATABASE_URL` (TimescaleDB DSN) — export it in the shell that launches the run.
2. `/etc/credstore/AYUMI_DATABASE_URL` (mode 600) — host default; no export needed when present.
3. Neither present → `StatsPersistenceError` — the run raises BEFORE the `TOURNAMENT_OK` summary line, so an otherwise-green scorecard still exits non-zero.

Builder/offline shells that legitimately cannot persist must set the explicit, documented opt-out **before** launching:

```bash
export AYUMI_DISABLE_DB_PERSIST=1   # documented explicit opt-out; never a silent skip
```

(The e4e9ffb8 evidence runs used exactly this opt-out. Omitting BOTH the DSN and the opt-out is the failure mode: the harness completes its pass, then dies at persistence.)

Related env, full chain for a builder shell:

```bash
export AYUMI_DUCKDB_PATH=/tmp/<tag>/ayumi_market.duckdb   # snapshot copy, NEVER the live DB (Finding 9)
export AYUMI_DISABLE_DB_PERSIST=1                          # or export AYUMI_DATABASE_URL=... when persistence is wanted
```

Note `AYUMI_DATABASE_URL` (stats persistence DSN) and `AYUMI_DUCKDB_PATH` (bar source) are different variables serving different layers — do not conflate them when propagating shell env.
