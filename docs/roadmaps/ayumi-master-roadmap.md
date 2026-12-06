# Ayumi Master Roadmap — Canonical Source of Truth

> **This document supersedes all prior plan, quest, and roadmap documents.**
> If any other doc conflicts with this one, this one wins.
> Decision log: `docs/decisions/decision-log.md`
> Last updated: 2026-12-07 (rev 12 — bounded research pilot v2.0.1 closed + experiment re-sourcing plan AUTHORIZED; see Current State. Prior: 2026-12-01 rev 11 — clone-swap deploy flip live, rosters active off main, record-everything complete; live snapshot: `docs/roadmaps/status-2026-12-01.md`)

---

## ⚠️ Environment Debt Notice — 2026-11-01 security patch wave (from Ava; read before next session)

**What changed 2026-11-01** (owner-approved CVE remediation; workspace card `254fdd5e`, sweep report workspace `docs/audits/cve-sweep-2026-11.md`): `.venv` security-patched — 19 packages upgraded. Headlines: `certifi→2026.10.18` (CRITICAL CA-compromise fix), `pillow→13.0.0` (October 85-advisory wave), `aiohttp→3.14.4`, `anyio→4.14.2`, `urllib3→2.8.0`, `starlette→1.10.0`, `Twisted→26.10.0`, `cryptography→50.0.2`, `pyOpenSSL→26.4.0`, plus Mako 1.4.3 / msgpack 1.2.4 / soupsieve 3.0.4 / idna 3.20 / multidict 6.9.1 / httplib2 0.32.1 / Werkzeug 3.1.9 / pyasn1 0.6.5 / pip 26.2.2 / setuptools 84.2.1. Core pins (fastapi/numpy/pandas/requests/uvicorn) untouched. OSV re-query post-upgrade: **0 vulnerable of 285**.

**Dependency pins now deliberately violated (security > stale pins):**
- `ctrader-open-api 0.9.2` pins `pyOpenSSL==24.1.0` → now 26.4.0 (new violation); pins `protobuf==3.20.1` → 7.36.2 (pre-existing)
- `ctrader-fix 0.1.1` pins `Twisted==21.7.0` → now 26.10.0 (was already 24.3.0 before this wave — pre-existing)

**Next-session obligations (do these when resuming Ayumi work):**
1. **Live cTrader smoke test at session boot** — imports verified clean 2026-11-01 on the new stack, but no live-API session has run against cryptography 50 / pyOpenSSL 26 / Twisted 26 yet. Watch TLS handshake + quote/order flows.
2. **Pin modernization debt:** bump or fork `ctrader-open-api`/`ctrader-fix` so declared pins match the modern stack, then re-lock. Do not silently re-pin the old versions back.
3. **Full pytest suite** — a complete run was in flight during the patch wave (results: workspace card `254fdd5e` / `/tmp/ayumi-pytest-full.log`). No pre-patch baseline was captured, so triage failures by test subject, not by assumption.
4. Infra context from the same wave: ayumi-redis → 8.6.6-alpine (config identical), ayumi-timescaledb → PG 17.11+ image, both moved to `ayumi_net` (bot connects via published 127.0.0.1 ports — unchanged), pre-patch DB dump: `data/timescaledb/backups/dumpall-pre-pg1711-20261101T161103.sql`.

---

## Objective

Build and run a profitable automated forex trading bot on the **FTMO 1-Step Standard $10,000** challenge, pass it, and get funded.

## FTMO Profile (LOCKED)

| Parameter | Value |
|-----------|-------|
| Account type | 1-Step Standard |
| Starting balance | $10,000 |
| Daily loss limit | 5% ($500) |
| Max total loss | 10% ($1,000) |
| Profit target | 10% ($1,000) |
| Min trading days | 0 (no minimum) |
| Profit split | 90% |
| Leverage | 1:30 (retail) |
| Max position size | Per FTMO symbol limits |

---

## Current State (2026-12-07, rev 12) — research system validated + experiment re-sourcing AUTHORIZED

**Bounded research pilot v2.0.1 closed 2026-12-07 (workspace repo, closeout commit 63fd72e6):** a
three-packet research workflow (exact per-unit allowlists, disk-first receipt accounting, ledger
admission rows, independent review with rework cycles, closeout review) ran end-to-end within its
ceilings (17/42 external attempts, 7.5/8.0 collector hours, 4.5/4.0 reviewer hours with a recorded
0.5h overrun). All packets accepted. The workflow itself is the deliverable: it is now the
reference pattern for bounded research at Ayumi. Full record: workspace
`data/research/ayumi-quant/pilot-v2-ledger.jsonl` (on-disk) + committed decision docs
(closeout report, experiment re-sourcing plan, packet syntheses + review verdicts).

**Pilot findings (documented, not yet empirical):** LBO (breakout/session-momentum) holds the only
cost-stressed positive in the corpus (PF 2.068 — in-sample, pre-fix-era, 15 trades) and srmr_plus
has three unreconciled measurements (PF 1.29/71t vs 12-cell PF 0.36 vs 0 closed trades/4.75y). No
edge claim is established; the corpus's own validation-process gaps (19 documented — unattributable
DSR verdicts, missing experiment run ledger, unstated run conditions, XAUUSD pip mis-sizing) are
catalogued with 20 demanded improvements (B3 core outputs).

**Experiment re-sourcing plan AUTHORIZED (Craig, 2026-12-07):** two pre-registered falsifiable
experiments + binding preconditions — (1) LBO walk-forward validation (≥5 OOS windows, pass
PF≥1.3 with ≥60 trades, DD≤5%, frequency disqualification <30 trades, post-fix data only);
(2) srmr_plus 3-arm dedup comparison (QUIET-only baseline vs L1 vs L2, pre-registered
falsification criteria). Trust gates: every run ledgered/conditioned/candidate-named; verdicts
selection-adjusted (DSR on **effective-N**, ratified by Craig); failed gates reported as "not yet
demonstrated", never spun. Plan doc: workspace `data/research/ayumi-quant/experiment-resourcing-plan.md`.

**FTMO daily-loss note (owner ruling 2026-12-07):** the paper config's 3% daily loss is a
deliberate Craig-authored conservative buffer under FTMO's real 5% limit — not a defect.

**Next:** pre-flight engineering wave (XAUUSD pip fix + verification, harness wiring check,
experiment-ledger re-instantiation, min_windows threshold fix, strategy-layer dedup) → experiment 1
(LBO walk-forward) → experiment 2 (srmr_plus 3-arm). Queue: exit-geometry ruling (1.0R capturable
reward vs 1.5R floor), external corroboration retry for the two recommended families.

## Current State (2026-12-01, rev 11) — deploy flip live, rosters active [HISTORICAL]

**Deploy model changed 2026-12-01 (card 86a4184e; PRs #30/#32 landed):** the
service tree `/home/ava-agent/services/ayumi-engine` is now a direct clone of
`origin/main` (clone-swap flip complete). Deploy = fetch + ff-only + roster
restart per `docs/runbooks/ayumi-engine-service.md`; rollback tree
`ayumi-engine.bak-20261201`; NEVER per-card deploys (dist-release policy:
weekly Wed windows, Tomoe-only, Craig present).

**Live:** both rosters (`ayumi-demo-roster` @468***02 / @4973***6), broker and
engine units active off main; warmup seeding parity OK; bindings verified;
broker holds the single cTrader connection (RULE #1). CI is a selective+
parallel matrix (PR #26) with the 5-min ci-watcher timer auto-merging green
+ Rin-cleared PRs; builders never sleep-poll CI.

**Data layer:** record-everything complete on main (exit ledger `eb8063b8`/PR
#34, regime context `9351d23d`/PR #35, exit analytics `ce9c7be2`/PR #36);
`entry_confidence` NULL by design until ConfluenceScorer wiring (card
`5ec8c8d4`). **Live rosters still run pre-PartB code** until the Wed
2026-12-02 deploy window lands the `e60dda8c` lineage to the rosters.

Full detail and open-card table: `docs/roadmaps/status-2026-12-01.md`.
Rev-10 context below is retained for history.

---

## Current State (2026-11-13, rev 10) — post-migration audit + tournament deferral [HISTORICAL]

**Owner ruling 2026-11-13 (binding): TOURNAMENT DEFERRED.** No tournament work until (a) data collection and (b) the strategy engine (everything up to the tournament) are operational. Deprioritized with it: tournament card b49034e4 track, first-runs matrix, smoke fail-loud guard hardening (e4e9ffb8), node re-pair urgency. The rev-9 "tournaments deferred until backtest + ML green" condition is superseded by this stronger ruling.

**Platform migration (2026-11-12, xeon → primary-host <host>) — operational consequences:**
- Repo canonical location: `/home/<user>/projects/Ayumi` (main @ 9d5ea17b, in-sync with `yozakura-ava/Ayumi`, private). Ava workspace: `/home/<user>/.openclaw/workspace`.
- **ava-worker-local node UNPAIRED** — heavy compute (tournaments, WF fan-out, factory waves) OFFLINE. Re-pair is owner-gated; runbook `docs/runbooks/ava-worker-local-node.md`. Machine (avaworker) alive per Tailscale probe 2026-11-13.
- **Data pipeline liveness UNVERIFIED**: no ayumi timers/containers on primary-host (verified 2026-11-13). The daily broker-bar updater (06:10 Toronto) + TimescaleDB/Redis ran host-side pre-migration (xeon). Xeon is unreachable from primary-host (Tailscale ACL) — verify updater/cron/alerts via XeonAva a2a or Owner before relying on bar freshness.
- Workspace tooling partially absent post-migration (forward-only rebuild): sprint-planning lobster pipeline, `agent_dispatch.py`, `handoff_protocol.py` NOT on primary-host. BQES core IS present (`bqes/`, `precomplete_gate.py`, `run_test_scope.sh`, `checkpoint_writer.py`).

**Audit 2026-11-13** (full evidence: workspace `data/audits/ayumi-audit-2026-11-13/`, 5 reports):
- **CI on main RED 7-straight** (2026-11-13 01:08→09:09Z): two TEST defects, not product regressions — (1) `test_session_resolution` allowlist test fails full-suite ordering only (introduced 0ee8374e; passes in isolation — why targeted lanes stayed green); (2) `TestDailyReset` UTC-vs-Toronto date flake (fires 00:00–05:00Z only; `blend_runner.py:279` is correct). Fix card `cdbc2419` (urgent, root-caused, dispatched).
- **Smoke fail-loud guard partial-skip false-green CONFIRMED**: harness swallows per-strategy failures into `skipped:true` rows (`harness.py:1089-1145`); loudness is CLI-only (`run_tournament.py:232-247`, rows==0). A half-broken smoke still exits 0. Card `e4e9ffb8` (valid, deprioritized with tournament).
- **Repo hygiene**: tracked junk root files (`1`, `devnull`), ≥3 stale merged worktrees, 34 branches, 10 dependabot PRs stale ~8 weeks. Card `a3910bae`.
- Workboard: 4 pre-existing active cards (`eb9b192a` fx data path, `46e46ae0` host test lane, `04c0560e` market-data store, `3329749a` Stage-B cycle-2 specs) + the 3 new above. Three await Owner rulings.

**Owner rulings 2026-11-13 (ask_user, on record) — data-path direction set:**
1. **fx import gate: WIDEN NOW** — the 2026-11-06 unfreeze covers imports; EURUSD/GBPUSD/USDJPY land in DuckDB this sprint (card eb9b192a unblocked).
2. **Host deps: INSTALL, security-gated** — all 7 missing test-lane deps install at latest safe versions ONLY after malware + CVE sweep (no unpatched high/critical); sweeps run as subagents; installs pinned to validated versions.
3. **Xeon updater RETIRED** — updating no longer runs on xeon; ALL updating handled on primary-host. The 04c0560e store/updater re-homing is the confirmed direction; xeon is export-only (one-time history migration, specced as a child card).

Sprint: `2026-11-13-data-engine-recovery` (workspace `docs/plans/sprint-2026-11-13-data-engine-recovery.md`) — merge hold active: no merges to main until cdbc2419 lands AND one full green CI run is observed.

**Next path (rev 10, per Owner 2026-11-13):**
1. **Green CI** — card `cdbc2419` dispatched 2026-11-13; next push to main must be green.
2. **Data collection operational** — verify/restore the daily updater post-migration; fx import-gate widening beyond XAUUSD + bars refresh (`eb9b192a`); central market-data store path decision (`04c0560e`, decompose before build); host test-lane health (`46e46ae0`).
3. **Strategy engine operational (up to tournament)** — Stage-B cycle-2 specs (`3329749a`, dispatch-ready); rev-9 factory/calibration levers that do NOT need the node.
4. **Deferred until 2+3 done:** tournament, first-runs matrix, node re-pair, smoke-guard hardening, dependabot batch.

## Prior State (2026-10-26, rev 9)

### Sprint 2026-10-26-ayumi-running-state — COMPLETE (all phases closed, Rin-approved merges)
> Plan: workspace `docs/plans/sprint-2026-10-26-ayumi-running-state.md`; council review `workspace data/audits/ayumi-sprint-council-2026-10-26.md`; genesis readiness record published (0.90, honest below-gate with phase-0-resolved vetoes).

- **Data pipeline LIVE:** daily broker-bar updater (`scripts/update_market_bars.py`, merge d6270b31, cron 06:10 Toronto) — XAUUSD→GBPUSD/USDJPY/EURUSD × M1/M5/M15/M30/H1, idempotent upserts, 48h fail-loud freshness gate + ops alerts. Node delivery: 7-day CSV exports in `data/exports/market_bars/` (TimescaleDB unreachable from node — by design). Legacy CSVs are a DIFFERENT feed (~0 bar parity); retirement card 6f6d663b.
- **Worker node proven:** ava-worker-local exec + repo/venv verified; gateway/node filesystems SEPARATE (marker-tested 3× bidirectionally — do not re-litigate); heavy jobs run node-side via the documented pattern (`docs/runbooks/worker-node-heavy-jobs.md`). Broker history depth measured: XAUUSD H1 to 2010 (16y) from broker; market_bars H1 holds ~16 months.
- **Backtest validated:** card 96f2c700 (merge f89d1d0fa) — walk-forwards on fresh market_bars; trade counts reconcile EXACTLY vs 2026-09-07 revalidation (H1 296→296, M15 1895→1895); integrity gate PASS.
- **ML revived:** card 51bed13f (merge b4529528) — confidence learner trained on fresh XAUUSD H1, genuine node-side run: holdout accuracy 0.612 / Brier 0.2385. Known drift (scope card 863b5d4f): learner is a 4th uncalibrated confidence quantity the spec never names — wiring decision pending.
- **Factory unblocked + first end-to-end cycle:** import defect fixed (4f3098d8, merge a0c1b5d3, 327 tests); candidate cycle ran on the node (factory candidate → 5-window WF → ConfidenceEngine scored 43 signals). ALL 43 blocked by SpreadGate (2.5 pips vs 2.0 default) — engine correct, thresholds are the next lever.
- **Cabal live:** forward-test service active on XAUUSD SRMR+ (blend).

### Owner rulings 2026-10-26 (binding)
1. Broker bars for bar refresh; Dukascopy harvester ONLY for tick data.
2. Sequential phases (data → backtest → ML → factory); tournaments deferred until backtest + ML green (now met).
3. ava-worker-local is the heavy-compute node; GPU only on explicit per-job Owner approval, CPU-only default.
4. **Timeframe scope: H1 and lower ONLY for strategy work; M15/M5 are the scalp-trading focus.** M30 optional bridge; M1 for signal timing, not standalone scalps initially.
5. Tournament (b49034e4) is PREMATURE until the factory produces a FIELD of backtested, confidence-scored strategies to rank.

### Strategy-production wave 1 (2026-10-26, sprint 2026-10-26-strategy-production — IN FLIGHT)
> Plan: workspace `docs/plans/sprint-2026-10-26-strategy-production.md` (6/6 preflight gates); council `workspace data/audits/strategy-production-council-2026-10-26.md` (PROCEED_WITH_CHANGES, all findings dispositioned); genesis readiness 0.91 (one live veto: fan-out wall-time, resolves via the runner's pilot gate).

- **Phase 0a DONE — slippage fill model restored** (merge `e694b2b0`): deleted module rebuilt AST-identical (795/795 code nodes vs 59a4d2be original), wired via `BacktestConfig.fill_model_config` (legacy flat-slippage path pinned byte-identical), 51 tests ×3 green incl. XAUUSD sanity bound (M15 0.92× / M5 0.56× spread).
- **Phase 0b DONE — spread sampler live** (merge `5d38ab4e`): `scripts/sample_spreads.py` real invocation recorded 2.0 pips; per-TF SpreadGate PROVISIONAL 3.0 pips (bootstrap; p90 re-cut after 1 week of samples); one source-of-truth stats file designed to feed gate AND cost model; cron 06:25 UTC daily.
- **Phase 0c DONE — deep-history backfill + admission rules** (merge `3bb1ff08`): XAUUSD H1 5,020→**15,003 bars (30.6 mo)**, M15 50,010 (25.7 mo), M5 150,030 (25.7 mo); integrity gate PASS ×3; `data_admission.py` rules + fail-loud checker; **M5 ADMITTED — M5 stays in wave 1** (no symbol swap; Owner's XAUUSD-only ruling held over council's GBP/JPY suggestion). Node delivery: md5-verified CSVs on ava-worker-local.
- **Phase 1 DONE — template library v1** (merge `58c12b71`): 51 XAUUSD candidates, 3 proven-anchor families × 17 (H1 2×2, M15 full 3×3, M5 2×2 admission-gated) = 255 WF trials ≤ 700 council ceiling; ≤3 params × 3-4 values; regen byte-identical ×2; provenance note: phase-1 clearance authored by orchestrator finisher in rin-role (supersede-able by a native Rin re-review).
- **Phase 2 DONE — fan-out wave complete** (merge `54e7a02b`): 51/51 candidates completed, cost model applied 51/51, 6,328 signals / 6,253 blocked, wall ≈1h52m vs 16h budget, OOS freeze-first verified (`frozen_before_runs=true`); Rin APPROVE, clearance `4f5e1133`; precomplete 6/6; quality-gate ghost documented WITHOUT bypass (`--no-baseline-diff` + baseline isolation), DEBT card `be8274f1` filed for the gate bug.
- **Phase 3 DONE — survivor hygiene** (merge `23ddca27`, postmortem `8a85526f`; Rin REWORK→APPROVE, clearance `f3bf49e3` @ `cb1976f7`): hygiene_triage tool (BH-FDR, scale-honest DSR with per-trial TPY de-annualization, no-op/clone/LOWO/plateau/diversity gates), 68 scoped tests. **VERDICT: 0 survivors** — all 9 wave go/no-go passes (killzone-mom M15) have |SR| ≤ 0.515 vs E[maxSR|null] ≈ 2.69 (monotone bound, any TPY). Thresholds NOT relaxed. Grid honesty findings: only 29 distinct metric vectors of 51 nominal trials; no-op axes `srng` + `srmr`; 11 absurd |Sharpe| engine rows flagged (max +403.76).
- **Phase 4 DONE — field freeze** (merge `8a4b40cb`; Rin APPROVE zero findings, clearance `1378d9ad`): `field/field_freeze.json` eligibility **INELIGIBLE: field_empty** + Sprint-E sizing-first warning; eligibility comment posted on tournament card `b49034e4` (comment only); README regeneration path. **FUNNEL: 51 generated → 42 killed-by-costs → 9 entered hygiene → 9 killed-by-hygiene (DSR deflation) → 0 survivors.**
- **DSR debt disposition:** d9bfaabf premise STALE (Rin-verified; residual: local `_deflated_sharpe` omits E[maxSR|N] — future card); 8afa0fcd CONFIRMED real (annualized Sharpe into per-observation DSR; production-gate change, stays blocked, disclosed to tournament consumers); 5cc65c9e not smallest-fixable — partial mitigation shipped (trials.jsonl + TPY), skew/kurt-fallback caveat owner-visible.
- **Wave 2 levers (in order of leverage):** measured-spread p90 re-cut (sampler week completes ~2026-11-02); grid quality (kill no-op axes, enforce distinct-vector minimum, 29→51 real diversity); TPY from run 1 for exact p-values; more template families; learner wiring decision (863b5d4f); sizing fix (b921e99f) still gates ALL tournament compute.

### Next path (rev 9): maximize strategy production → find TRUE strategies
1. **Strategy production fan-out** (next sprint): template-driven candidate generation across H1/M15/M5, walk-forward validated + confidence-scored — build the field.
2. **Calibration lane:** per symbol/TF SpreadGate thresholds; regime-gate calibration (9aa3a94e); confidence calibration wiring (863b5d4f).
3. **Validation hardening (the 'TRUE' filter):** fix DSR unit bugs (d9bfaabf, 8afa0fcd), G5 return-series blocker (5cc65c9e), cost realism incl. slippage model debt (71e7b0b1 — CRITICAL for scalps: spread+slippage dominate M5/M15), multiple-testing/CPCV hygiene (srf tools exist: monte_carlo, drift_monitor, gonogo).
4. **Then tournaments** (b49034e4) — rank the real field under robustness matrices.
5. **Then FTMO pass 2 prep** (b921e99f, blocked) — volatility-scaled sizing vs the 3% daily-DD leash (Sprint E root cause).

## Prior State (2026-10-19, rev 8)

### Sprint E — COMPLETE: FTMO verdict NO-GO (2026-10-14)
> Verdict memo: `docs/reports/ftmo-verdict-memo-sprint-e-2026-10-14.md` (commits 19981952 / f0ba206e / b6436ff4). Card 37078a83 done. Grid: `reports/tournament/grid_stage1_4x5.md`.

- **Verdict: NO-GO.** N=12/20 staged cells (M3 finishing detached on node; cannot change the verdict). **T2 binding and absolute: 0/12 cells hold max daily DD ≤ 3.0%.** Sole T1 passer killzone_momentum M5 (+61.41%) fails T2 at 23.72% DD with 10 T3 breaches. T4 0/4 strategies. T6 UNEVALUABLE, NOT waived — ingest tool refused GO without it. NO-GO is independent of T6 (zero cells cleared T1–T5).
- **Root cause: position sizing, not strategy quality** — 12-for-12 daily-DD failures = sized for returns, not FTMO's leash. Owner ruling 4A: fix sizing BEFORE any further tournament compute.
- **Node routing FIXED + live-proven** (65170da3 done): root cause was `node=` being a routing no-op without `host="node"`. Standing rules: two-param exec `exec(host="node", node="ava-worker-local")` + identity probe (runbook `docs/runbooks/ava-worker-local-node.md`, workspace commit 51eac336e8c); tournament compute NEVER on xeon (Owner). Upstream fail-loud issue filed: openclaw/openclaw#172260.
- **HIGH defect carded (7751d2e2):** `run_tournament.py` CLI path never wires cost_model — all rows `cost_modeled:false`. Costs only subtract → NO-GO robust, but no GO was ever claimable from these rows.
- **G3 cross-machine parity: requirement DROPPED permanently** (Owner 2026-10-14) — node-only forever; the never-xeon rule supersedes equivalence checks. Do not re-open.
- Prior gate table (G0–G6 detail) preserved in git history (rev 6, 9d139ad8).

### Cabal Go-Live Gate — BUILT + RATIFIED (2026-10-19, rev 8)
> Spec: `docs/specs/cabal-go-live-gate-1.1.0.md` (Owner APPROVED v1.1.0). Parent card 854240cb done; full chain record on trial collector 347f4b36 (workspace). Origin: Genesis HV-1 live discover 2026-10-19; ~6.5h request → ratified gate, ~12 min Owner interactive attention.

- **What it is:** the evidence gate between any signal pipeline and real money. Nothing reaches live/demo trading without: paper evidence beating a ratified bar (GATE-1/2) → live truth inputs — heartbeat freshness, tamper-evident audit chain, degraded-engine flags (GATE-3/6/8) → demo-cTrader stage with a four-axis sufficiency floor (GATE-4) → Ava review → **Owner per-signal sign-off with TTL; expired sign-off structurally cannot reach live state** (GATE-5) → post-arming re-evaluation that RECOMMENDS disarm but never executes it — only Owner's recorded disarm clears a signal (GATE-9) → every decision replayable from the audit store alone (NFR-4). Nominations are records, not orders — the outbox type carries no size/price/venue field at all (GATE-7). Fails closed everywhere: unratified bar, stale heartbeat, unbound numbers, corrupt store — all BLOCK.
- **Status — ALL FOUR SLICES MERGED** to `src/forex_bot/cabal_gate/` (12 modules) on main: 90676d6b (S1 evaluator + consumer seam) → 52859515 (S2 truth inputs + audit store) → f553c7e4 (S3 demo stage + outbox) → c12403fa (S4 sign-off + re-eval + full replay). 230 tests green, ruff/mypy clean, 5× Rin APPROVE (one rework round: S2 write-guard blind spot caught by reviewer injection probe, fixed, probe kept as a permanent regression test).
- **Ratified by Owner 2026-10-19 (ask_user, on record):** **Bar v1.0.0** — min_trade_count=30 · min_win_rate=0.55 (best_of_n=3) · max_drawdown=0.05 FRACTION_OF_PEAK · demo floor 20 fills / 14d / 2.0× slippage / 30d age · sign_off_ttl=7d · re_eval_cadence=6h · heartbeat_bound=15min. A4 legacy signals = **capped pilot**. Grandfathering as written (bar swaps re-evaluate live signals, never silently invalidate). NFR-1 one-screen case format accepted. **Production stays WITHHELD — state 3, Owner-gated forever.**
- **Remaining:** card c9a291be (light lane) writes Bar v1.0.0 into the gate registry → gate operational for real paper evaluations; outcome evidence begins then. Non-blocking DEBT: a34af303 (armed_signals semantics), 959bd469 (signoff docstring / stale-armed read / unbound-cadence arming).
- **Relationship to existing plans (Owner 2026-10-19): this gate does NOT supersede the crypto trading component plans (Cabal crypto signal pipeline, Phase 0.6 crypto symbol expansion, EI proxy work) or the PRIMARY LANE above.** It is additive go/no-go infrastructure: any signal source — forex blend or crypto pipeline — now has a mandatory, fail-closed path from paper evidence to live authorization. Crypto components follow their existing roadmap unchanged; when they are ready for go-live, they route THROUGH this gate (paper bar → demo stage → Owner sign-off) instead of needing a bespoke promotion process.

### PRIMARY LANE (Owner 2026-10-14): strategy factory + confidence engine + research hopper
> Owner: "Our primary goal right now is the strategy factory, our confidence engine and the research hopper FOR the strategy factory. Until we get that sorted right we won't be FTMO ready."

| # | Track | Card | Status |
|---|-------|------|--------|
| 1 | Confidence unification — shared scoring abstraction SPEC (signal-time confidence + ML meta-confidence + PBO/CPCV validity → scorecards/ranking/verdicts) | df08ce02 | ✅ DONE 2026-10-14 — v1.2, 760 lines, Rin REWORK→APPROVE (2 rounds); ranking additive-only by default (tiered = opt-in), PBO gate advisory-by-default w/ trip-wire + expiry; impl decomposed §9 I1–I7 + I4a/I4b (16 SP) ready to cut |
| 2 | R&D Hopper engine — Satsuki design v1 review + HR41 decomposition into G-batch builds (`docs/roadmaps/strategy-factory/rd-hopper-engine-design.md`) | 222fba1e | todo/high — design exists, never reviewed/built |
| 3 | Tournament smoke tests red (fixture drift post-4825ffe7) | b44b96ba | todo — quick gate-honesty fix |
| 4 | Audit debt batch (tournament spec refresh, health-file divergence, cpu_guard quoting hazard) | 1e5c8486 | todo |
| — | DSR unit bugs (annualized vs unit Sharpe into DSR inputs) | d9bfaabf + 8afa0fcd | todo (tsubaki) — feeds the confidence/stats lane |

**Owner rulings locked 2026-10-14** (grilling tree fully resolved, `data/sprint-plans/ayumi-PROJECT-2026-10-14-grilling.json`):
- **Q2 = PBO promotion gate 0.30 STRICT + tier labels**: promote <0.30 / conditional 0.30–0.50 / reject ≥0.50 (`srf/pbo.py:47` default 0.5 must not silently govern promotion).
- **Q3 = FULL unification** of confidence + validity into scorecards — spec-first gate (df08ce02, Rin reviews spec before code).
- **Q4 = sizing before compute** (card b921e99f, queued behind primary lane).
- **Q5 = parity requirement dropped permanently** (node-only forever).
- **Q6 = upstream fail-loud filed** (openclaw/openclaw#172260).

### FTMO viability pass 2 (QUEUED behind primary lane — do not start early)
1. Position sizing vs 3% daily DD (b921e99f) — volatility-scaled, design-first (BQES).
2. Cost wiring fix (7751d2e2) — wire gate-2 cost model into the CLI path.
3. G5 DSR series persistence (8320a1e9) — per-trial return series + archetype-level cells so T6 becomes evaluable.
4. SINGLE staged re-run on node (two-param exec + identity probe; never xeon) → verdict memo v2.

### System state (audit 2026-10-14 — YELLOW)
- Focused audit (factory / confidence / tournament): `docs/audits/ayumi-audit-2026-10-14.md` + ledger `data/audits/ayumi-ledger.json` (workspace). Factory Sprint C verified complete; tournament concluded NO-GO same day.
- Forward test healthy: `ayumi-forward-test.service` up since 2026-10-12 21:56 UTC, authenticated, FTMO guard green.
- Open carried items: timescaledb/redis revive-or-retire (Owner), repo dirt in Ayumi main tree (5 entries — other lanes), workboard claim-lifecycle anomaly (4bf3d58c, riko).

---

## Prior State (2026-07-22 — rev 4, strategy factory pivot)

### Jul 22 SRF Re-sweep + Strategy Factory Pivot

> **Key insight (Jul 22):** Per-strategy per-window Go/No-Go gates are the wrong abstraction.
> A strategy with PF=0.8 in chop + PF=2.5 in trends is a valuable blend component.
> The path forward is regime-aware blending, not per-strategy gates.

| Strategy | Best Pair/TF | Mean PF | Mean WR | Status |
|----------|-------------|---------|---------|--------|
| killzone_momentum | XAUUSD H1 | 0.93 | 57.5% | Trend-dependent — bleeds in chop |
| srmr_plus | XAUUSD H1 | 3.96 | 56.7% | Strong but low trade count |
| srmr_plus | EURUSD M15 | 1.75 | 50.3% | Closest to consistent edge |
| volatility_regime_breakout | XAUUSD M15 | 3.38 | 58.9% | Real edge, starved for volume |
| volatility_squeeze (fixed) | XAUUSD M15 | 0.79 | 50.2% | Fixed but no edge |
| donchian_atr_trend_v2 (NEW) | XAUUSD H1 | 1.97 | 65.8% | Best new candidate |
| dual_tf_squeeze_pro (NEW) | XAUUSD M15 | N/A | N/A | Too restrictive — 3 signals/5000 bars |
| ttc_xauusd | XAUUSD M15 | 0.80 | 47.3% | OVERFIT — lookback=10 lifts to PF=1.32 |

**Finding:** All strategies show real edge in trending windows (PF=2-4) but bleed in choppy periods. Portfolio blend evaluation is the correct assessment method.

### What We Have

**Data Layer:**
- DuckDB (`ayumi_market.duckdb`, 53GB): 429M ticks, 306M bars
- Coverage:
  - EURUSD: M5/M15/H1/H4/D1 ✅ (2020-01 → 2026-07)
  - GBPUSD: M5/M15/H1/H4/D1 ✅ (2020-01 → 2026-07)
  - XAUUSD: M5/M15/H1/H4/D1 ✅ (2022-01 → 2026-07)
  - USDJPY: ❌ NO DATA (smoke test only — 120 H1 bars)

**Strategies (18 built, 10 with SRF runs as of Jul 22):**
- Active candidates: `killzone_momentum`, `srmr_plus`, `volatility_regime_breakout` (fixed), `volatility_squeeze` (fixed), `donchian_atr_trend_v2` (NEW), `dual_tf_squeeze_pro` (NEW), `ttc_xauusd` (tunable)
- Deprecated: `bb_rsi_reversion` (PF<0.3), `donchian_atr_trend` v1 (PF<0.15), `london_breakout_retest` (FX zero-trade)
- Tier 3 (built, no SRF): `momentum`, `mtf_filtered_momentum`, `rsi_threshold`, `session_breakout`, `session_range_mean_reversion`, `session_range_mr_ict_filtered`

**Infrastructure:**
- cTrader order chain proven (Jun 25, 2026)
- Forward test infrastructure with health monitoring
- Risk engine: position sizing, kill switch, FTMO guard, daily audit
- SRF framework: walk-forward, Monte Carlo, PBO, parameter stability
- Quant: bootstrap CIs, multiple testing correction, ICIR, OOS gate
- Regime detector: ATR/ADX-based with conditional allocation (commit 615bf3a, Jul 21)
- ML: confidence_learner (RandomForest), blend_optimizer (Optuna), per_symbol_configs

### What's Missing

| Gap | Impact |
|-----|--------|
| No USDJPY data | Can't trade USDJPY (target pair) |
| No final strategy blend selected | Can't launch forward test |
| Portfolio blend driver not wired | Can't run multi-strategy forward test |
| FTMO trailing guard not implemented | Risk of breaching max loss |
| No news blackout | Risk of trading into volatility spikes |
| Regime detector not wired | Can't gate strategies by market state |
| No CI/CD | No automated test runs on push |

---

## Phase Plan: Now → FTMO Challenge

### Phase 0: Data Completeness (partially complete — expansion planned)
> Goal: Fill data gaps for existing pairs AND plan new symbols for blend diversification.

- [x] **0.1** Download USDJPY tick data — DONE 2026-09-17 (79.19M ticks 2020-01→2026-09-15, Dukascopy bi5_gap_fill; evidence: card 75ad56c6, /tmp/usdjpy_import.log)
- [x] **0.2** ~~Update GBPUSD data~~ — confirmed current (Jul 2026)
- [x] **0.3** Aggregate ticks → bars for USDJPY — DONE 2026-09-17 (M1..D1 in ayumi_market.duckdb; M1 1,115,178 / M5 224,218 / M15 74,751 / M30 37,376 / H1 18,688 / H4 5,264 / D1 1,024 bars)
- [x] **0.4** Validate data quality — DONE 2026-09-17 (health_check_tick_pipeline.py OK; qa_market_data.py exit 0, report reports/qa-report-2026-09-17.md; only 8 weekday gaps in 584 day-CSVs, all market holidays)
- [ ] **0.5** Download Dukascopy crisis period data (2020-03 COVID, 2022-02 Ukraine) for stress testing
- [ ] **0.6** Expand symbol coverage for blend diversification (post-FTMO baseline):
  - Priority candidates: AUDUSD, USDCHF, NZDUSD (carry-trade diversification)
  - DXY (dollar index, inverse correlation), Brent crude
  - Crypto (via Cabal pipeline): BTCUSD, ETHUSD

**Data pipeline runbook:** `docs/runbooks/data-pipeline.md`

**Target pairs (immediate):** EURUSD, GBPUSD, USDJPY, XAUUSD
**Target pairs (expansion):** AUDUSD, USDCHF, DXY, BTCUSD
**Target timeframes:** M5, M15, H1, H4, D1

### Phase 1: Strategy Factory → Portfolio Blend (rev 4 — Jul 22 pivot)
> Goal: Profile each strategy by regime, select complementary blend, validate FTMO viability.
>
> **Key insight (Jul 22):** Per-strategy Go/No-Go gates are the wrong abstraction.
> A strategy with PF=0.8 in chop + PF=2.5 in trends is a valuable blend component.
> Evaluate the PORTFOLIO, not the individual.

#### 1A: Strategy Repair + New Builds — ✅ COMPLETE (Jul 22)

- [x] **1A.1** ttc_xauusd — OVERFIT verdict (Jul 22). PF=8 was research doc misattribution. Actual PF=0.80, WR=47.3%. Tunable: lookback 5→10 lifts PF to 1.32.
- [x] **1A.2** Fix `volatility_squeeze` zero-trade bug — FIXED (commit 788c82b). adx_min 20→15, any_release mode, rsi_period separated.
- [x] **1A.3** Fix `volatility_regime_breakout` zero-trade bug — FIXED (commit 1874099). vol_expansion_ratio=1.5 trigger added.
- [x] **1A.4** killzone_momentum — M15 PF=0.97, H1 PF=0.93. Previous PF=21.5 was single-window anomaly. Trend-dependent, not independently viable.
- [x] **1A.5** srmr_plus — Tuning applied. PF=1.75 EURUSD M15, PF=3.96 XAUUSD H1 but inconsistent.
- [x] **1A.6** Deprecated `bb_rsi_reversion`, `donchian_atr_trend` v1.
- [x] **1A.7** `london_breakout_retest` — REVIVED Jul 22: PF=3.98 zero-cost, **PF=2.07 under FTMO realistic costs**, 7.3 trades/year on XAUUSD M15, 80% WR. Robust under 5x slippage stress. Recommended blend gate: ADX[15,30] + LONDON session. (Previously marked deprecated — that was for FX; XAUUSD performance is strong.)
- [x] **1A.8** Build B.1 Donchian ATR Trailing Trend v2 (commit 0a89e37) — 22 tests, 144 trades smoke, PF=1.57
- [x] **1A.9** Build B.2 Dual-TF Squeeze Pro (commit b514b0a) — 16 tests. Too restrictive (3 signals/5000 bars). Needs gate relaxation.
- [x] **1A.10** Raise `MIN_TRADES_PER_WINDOW` 15→20 (commit f4d8ee2)

#### 1B: Strategy Regime Profiling — NEXT
> Goal: Understand WHEN each strategy wins and loses. Build a characterization matrix.

- [ ] **1B.1** Profile each strategy by regime (TRENDING/CHOPPY/VOLATILE/QUIET) using regime detector
  - Per-regime: PF, WR, trade count, DD profile, streak patterns
  - Per-session: Asia/London/NY performance breakdown
  - Per-timeframe: M15 vs H1 comparison
  - Output: `docs/research/strategy-profiles/` — one doc per strategy
- [ ] **1B.2** Compute pairwise correlation of strategy equity curves
  - Identify complementary pairs (low correlation = good diversification)
  - Identify redundant pairs (high correlation = pick one)
- [ ] **1B.3** Identify regime gaps — which regimes have NO winning strategy?
  - If chop has no winner → need a mean-reversion or range strategy
  - If volatile has no winner → need a breakout-volatility strategy
- [ ] **1B.4** Build B.3 London Breakout Retest (XAUUSD-tuned) — deferred until profile gaps identified

#### 1C: Confidence Enhancement
> Goal: Layer indicators and gates to improve signal quality.

**Layer 1 — Strategy Confidence** (`src/forex_bot/confidence/`):
- Multi-layer scoring: Strategy Score → Confluence Boost → Gate Validator → Final Score
- Gates: SpreadGate, SessionGate, VolatilityGate
- ML confidence learner: RandomForest per (symbol, timeframe)
- **Status:** Built, needs wiring to blend driver

**Layer 2 — Regime-Aware Gating (NEW — Jul 22):**
- Wire regime detector (`regime/detector.py`) as a signal gate
  - Shadow mode first: log regime classification per signal, don't gate
  - Analysis: does filtering CHOPPY/QUIET signals improve per-strategy PF?
  - If yes → activate as live gate with bypass flag
- Per-strategy regime affinity: assign each strategy its best-performing regimes
  - e.g., Donchian ATR → only fire in TRENDING; SRMR+ → only fire in CHOPPY

**Layer 3 — Signal Confidence Engine (spec v2.3):**
- TTC/TBD confluence framework — 8-stage pipeline
- Status: Design complete, modules exist in `signal_engine/`, need integration
- Lower priority than Layer 2 for near-term FTMO push

- [ ] **1C.1** Wire regime detector in shadow mode — log classification per signal
- [ ] **1C.2** Analyze: does regime filtering improve signal quality?
- [ ] **1C.3** If yes → implement per-strategy regime affinity gates
- [ ] **1C.4** Wire ML confidence learner to blend driver
- [ ] **1C.5** Calibrate gate thresholds using historical trade data
- [ ] **1C.6** Audit signal_engine/ modules against v2.3 spec (deferred to post-FTMO)

#### 1D: Blend Selection + Validation
> Goal: Select complementary strategies, validate the PORTFOLIO meets FTMO criteria.

- [ ] **1D.1** Run portfolio blend backtest with all profiled strategies
  - Combined equity curve across full data
  - FTMO viability: overall PF > 1.0, max DD < 10%, daily DD < 5%
  - Profit target: does cumulative P&L reach +10%?
- [ ] **1D.2** Use ML blend_optimizer to search strategy weight combinations
  - Optuna sweep: which strategies, what weights, what regime filters
- [ ] **1D.3** Run Monte Carlo on blended equity curve (1,000 simulations)
- [ ] **1D.4** Run PBO on blend parameters
- [ ] **1D.5** Walk-forward validate the SELECTED BLEND (not individual strategies)
- [ ] **1D.6** Document blend selection rationale in `docs/decisions/strategy-blend-selection.md`

**Trade Volume Gate (Owner directive Jul 22):** Blend must average ≥1 trade/day (~250/year) before FTMO challenge start. Current blend produces ~38/year. 7x gap requires symbol + strategy + confidence expansion.

**Gate:** Blend backtest passes FTMO sim (PF > 1.0, max DD < 10%, daily DD < 5%, ≥250 trades/year) → Phase 2.

#### 1E: Strategy Factory Sprint (Jul 22 — 17:38 to 21:55 EDT)
> Goal: Discover + validate high-edge strategies to expand the blend.
> 4-hour work block. Owner directive (Owner): keep working autonomously, find things that move toward FTMO viability.

**Outcomes:**

- [x] **1E.1** London Breakout Retest validated end-to-end on XAUUSD M15. Cost-stress tested at 5 levels. Robust strategy. Wired into `scripts/launch_blend_forward_test.py` as 5th strategy. Files: `tests/strategies/test_london_breakout_retest.py`, `scripts/test_lbo_gated.py`, `scripts/lbo_cost_stress.py`, `docs/research/strategy-profiles/london_breakout_retest_2026-07-22.md`.

- [x] **1E.2** **Bug #4 FIXED**: `RegimeDetector.detect_current()` returns only TRENDING/CHOPPY when called on 60-bar windows. The detector needs ≥100-bar windows (`atr_lookback=50` + `adx_period=14` warmup) to classify VOLATILE/QUIET. All prior cached labels were missing QUIET/VOLATILE bars. **This invalidated much of the prior session's confidence in the gated blend** — see debt cards for re-validation requirements.

- [x] **1E.3** **Bug #3 FIXED**: `SRMRPlusConfig()` defaults to `symbol=None`, raises ValueError on `.evaluate()`. All prior SRMR+ calls were silently failing. Fixed in `scripts/gate_loosening_study.py`, `scripts/run_blend_5strat.py`, and `scripts/launch_blend_forward_test.py`.

- [x] **1E.4** **Bug #1 FIXED**: pandas Series `[-1]` is label-based, returns KeyError on RangeIndex. ADX precompute was storing 0 for all bars via silent `except: pass`. Fixed to `Series.iloc[-1]`.

- [x] **1E.5** **Bug #2 FIXED**: `timestamp_utc` column has mixed scales (sec for most symbols, ms for GBPUSD M1). Auto-detect via `value > 1e12`. Fixed in all loaders.

- [x] **1E.6** Gate loosening study re-run with corrected cache. **Result inverts prior finding**: SRMR+ baseline is genuinely profitable (71 trades, PF=1.29, +$333, DD=3%, WR=68%) — QUIET-only regime filter is load-bearing, not arbitrary. Adding CHOPPY to SRMR+ regime destroys edge (PF 1.29 → 0.84).

- [x] **1E.7** 5-strategy blend backtest written (`scripts/run_blend_5strat.py`). **Disagreement with original 4-strategy validation surfaced a position-management model mismatch** — needs reconciliation before trust is restored in blend numbers.

**Bug-Cache Validation Delta (with corrected 100-bar precompute):**

| Strategy | Original Cache | Corrected Cache | Implication |
|---|---|---|---|
| killzone_momentum | 81 trades, PF=1.235 | 73 trades, PF=0.943 | Slightly negative when full regime data exposed. adx_[15,30] loosening rescues (125 trades, PF=1.178). |
| srmr_plus (QUIET+LONDON) | 0 trades (silent crash) | 71 trades, PF=1.29 | Hidden edge — was crashing all along |
| dual_tf_squeeze_pro | 17 trades, PF=1.467 | 11 trades, PF=1.083 | Lower volume but still positive |
| donchian_atr_trend_v2 (H1) | 456 trades, PF=0.992 | 275 trades, PF=1.029 | Slightly positive at baseline; loosening destroys |

**LBO Cost-Stress (final, validates strategy):**

| Cost Scenario | PF | Net | DD | WR |
|---|---:|---:|---:|---:|
| Zero cost | 3.977 | $325 | 1.00% | 80.0% |
| **Realistic FTMO (2.5p + $3.5 + 0.2slip)** | **2.068** | **$159** | **1.28%** | **80.0%** |
| Worst case (5p + 1p slip) | 1.977 | $148 | 1.30% | 80.0% |

**Conclusions:**
1. **LBO is a real edge** — confirmed by cost-stress across 5 scenarios.
2. **Regime gates are load-bearing**, not arbitrary. Don't loosen SRMR+ beyond QUIET.
3. **The 250/day target is unrealistic** with retail strategies on XAUUSD. Realistic FTMO target: 50-150 trades/year.
4. **The original 4-strategy gated blend result (PF=1.74) is suspect** — needs re-validation against corrected cache.
5. **Cache fix is the highest-impact change** of the sprint.

**See:** `docs/research/strategy-profiles/consolidated_findings_2026-07-22.md` for full details.

### Phase 2: Blend Engine + Risk Wiring (2-3 days)
> Goal: Wire the selected blend into a single executable forward-test system.

- [ ] **2.1** Wire portfolio blend driver to forward test launcher
- [ ] **2.2** Implement FTMO trailing drawdown guard (track highest balance, floor at 90%)
- [ ] **2.3** Implement daily loss budget computation at session start
- [ ] **2.4** Implement news blackout (block entries ±5 min around high-impact events)
- [ ] **2.5** Implement per-strategy freeze (stop trading a strategy after N consecutive losses)
- [ ] **2.6** Implement currency exposure cap (max 3% net per currency)
- [ ] **2.7** Wire kill switch to blend driver (auto-stop on daily DD breach)
- [ ] **2.8** Run blend backtest with FTMO simulation across 2020-2026 data

**Risk Rules (LOCKED):**
- Per-trade: 0.5% default ($50), 1.0% hard cap ($100)
- Per-strategy: 1.5% max open risk
- Portfolio: ≤2% total open risk
- Recovery: 1-2% DD → review; 3-5% → cut to 0.25%; >5% → pause 24h
- Daily approaches 2.5% → stop trading for day
- Never hold through 23:30 CE(S)T without explicit intent
- Best Day Rule (once funded): no single day >50% of cumulative profit

**Gate:** Blend backtest passes FTMO sim (profit > 10%, max DD < 10%, daily DD < 5%) → Phase 3.

### Phase 3: cTrader Demo Validation (1-2 weeks)
> Goal: Validate the blend on a cTrader demo account — simultaneously testing strategy performance AND technical execution path.

- [ ] **3.1** Deploy blend to cTrader demo account with forward test launcher v2
- [ ] **3.2** Verify confidence engine gates signals correctly (no trades <0.40 confidence)
- [ ] **3.3** Verify position sizing respects confidence tiers (full/half/quarter)
- [ ] **3.4** Verify FTMO guard: daily DD tracking, trailing drawdown, kill switch armed
- [ ] **3.5** Run for minimum 5 trading days
- [ ] **3.6** Daily audit: P&L, DD, signal quality, execution quality, slippage, latency
- [ ] **3.7** Fix any issues found (latency, slippage, missed signals, order rejections, etc.)
- [ ] **3.8** Verify cTrader token lifecycle (refresh, expiry handling)
- [ ] **3.9** Verify reconnection logic (connection watchdog, self-healing)

**Gate:** 5 clean trading days with no execution errors + confidence engine performing as expected → Phase 4.

### Phase 4: FTMO Challenge Run (ongoing)
> Goal: Pass the FTMO 1-Step Standard $10K challenge.

- [ ] **4.1** Open FTMO 1-Step Standard $10K account
- [ ] **4.2** Deploy blend with live FTMO credentials
- [ ] **4.3** Run daily audit every trading day
- [ ] **4.4** Monitor: daily DD, total DD, profit progress, signal quality
- [ ] **4.5** Kill switch armed at all times
- [ ] **4.6** Pass challenge (10% profit, within DD limits)

**Gate:** Challenge passed → Phase 5 (funded trading).

### Phase 5: Funded Trading (ongoing)
> Goal: Generate consistent returns on funded account.

- [ ] **5.1** Switch to funded credentials
- [ ] **5.2** Scale per-trade risk per FTMO scaling plan
- [ ] **5.3** Weekly performance review
- [ ] **5.4** Monthly strategy review (re-validate edge, re-run walk-forward if needed)
- [ ] **5.5** Quarterly data refresh (download latest ticks, re-aggregate)

---

## Strategy Factory

The strategy factory is the system for developing, profiling, and blending strategies. It integrates four components:

### 1. Strategy Research Framework (SRF)

Location: `src/forex_bot/srf/`

- Walk-forward runner with rolling and anchored modes
- Go/No-Go gate (per-strategy, used for initial screening only — portfolio evaluation is the real gate)
- Monte Carlo simulation (1,000+ runs per strategy)
- PBO (Probability of Backtest Overfitting)
- Parameter stability analysis
- Per-window + per-trade persistence to research.duckdb

### 2. Regime Detector (NEW — Jul 21)

Location: `src/forex_bot/regime/detector.py`

- ATR/ADX-based market regime classification
- Four regimes: TRENDING (ADX>25), CHOPPY (ADX<20), VOLATILE (ATR pct>80%), QUIET (ATR pct<20%)
- Conditional allocation guidance per regime (size multiplier, max positions, preferred strategy types)
- **Status:** Built (commit 615bf3a), not yet wired as signal gate

### 3. ML Pipeline

Location: `src/forex_bot/ml/`

- `confidence_learner.py` — RandomForest per (symbol, timeframe) predicting win probability
- `blend_optimizer.py` — Optuna-based search over strategy combinations and weights
- `per_symbol_configs.py` — Optuna-tuned base confidence, KZ penalty, HTF penalty per pair
- `optuna_optimizer.py` — Parameter tuning sweeps
- `features.py` — Feature engineering pipeline
- **Status:** Built, needs wiring to blend driver

### 4. Confidence Engine

**Layer 1 — Strategy Confidence** (`src/forex_bot/confidence/`):
- Multi-layer: Strategy Score → Confluence Boost → Gate Validator → Final Score (0.0-1.0)
- Gates: SpreadGate, SessionGate, VolatilityGate
- Position sizing mapping: ≥0.65 full, 0.50-0.64 half, 0.40-0.49 quarter, <0.40 no trade

**Layer 2 — Signal Confidence Engine** (spec: `docs/forex/signal_confidence_engine.md` v2.3):
- TTC/TBD confluence framework — 8-stage pipeline
- Implementation: modules exist in `signal_engine/`, need integration
- Deferred to post-FTMO (Layer 2 regime gating is higher priority)

**Integration path:** strategies → regime detector (gate) → confidence engine (score) → blend driver (weight) → position sizer → forward test launcher

---

## Data Pipeline

### Download → Aggregate → Validate

```
1. Download ticks (Dukascopy)
   Use Docker SDK harvester only.
   See `docs/runbooks/data-pipeline.md` for exact commands.

2. Import ticks to DuckDB
   scripts/import_ticks.py --pair <PAIR> --input <TICK_FILE>

3. Aggregate ticks → bars
   scripts/aggregate_ticks_to_bars.py --pair <PAIR> --timeframes M5,M15,H1,H4,D1

4. Validate
   scripts/health_check_tick_pipeline.py --pair <PAIR>
   scripts/qa_market_data.py --pair <PAIR>  # gap analysis, density check
```

### DuckDB Schema

- `ticks`: symbol, timestamp_ms, bid, ask, spread
- `bars`: symbol, timeframe, timestamp_utc, open, high, low, close, volume, spread_pips
- `import_log`: import audit trail

---

## Test Runbook

### Quick Check (before any commit)
```bash
source .venv/bin/activate
python3 -m pytest tests/unit/ -q -x --timeout=30
```

### Strategy Tests (when touching strategies)
```bash
source .venv/bin/activate
python3 -m pytest tests/strategies/ -q -x --timeout=30
```

### Integration Tests (when touching cTrader/adapters)
```bash
source .venv/bin/activate
python3 -m pytest tests/integration/ -q -x --timeout=30 -m "not live"
```

### Full Suite (before merge to main, requires --full flag)
```bash
source .venv/bin/activate
python3 -m pytest tests/ -q --timeout=30 -m "not live"
```

### What NOT to run
- Never run bare `pytest tests/` during development — use targeted scope
- Never run `tests/e2e/test_live_*.py` without `--live` flag and explicit reason
- Never run SRF sweeps on full 6-year data during development (use 1-year sample first)

---

## Canonical Reference Docs

- `docs/decisions/decision-log.md` — All major decisions with rationale
- `docs/research/strategy-optimization-research.md` — Strategy tuning research
- `docs/research/ftmo-risk-and-port-sizing-2026-07.md` — FTMO risk rules detail
- `docs/research/icir-research-2026-07-08.md` — ICIR research
- `docs/research/oos-gate-research-2026-07-08.md` — OOS gate research
- `docs/specs/signal-confidence-engine-v2.3.md` — Confidence engine spec
- `docs/edges/*.md` — Strategy edge hypotheses
- `docs/runbooks/data-pipeline.md` — Data pipeline runbook
- `docs/runbooks/backtesting-strategy.md` — Backtesting runbook

---

*This is the canonical roadmap. All work should trace back to a phase and task here. If it's not in this roadmap, it doesn't get done.*

---

## Compute Offload: avaworker node (added 2026-09-14)

> Owner directive 2026-09-14: new worker node `avaworker` (Docker container on local
> workstation, stronger CPUs + GPU access) can offset heavy processing. Not yet wired
> for Ayumi dispatch; GPU use deferred (Owner: "don't worry about the GPU stuff tonight").

- **Policy (Owner, 2026-09-14 18:25):** avaworker is the DEFAULT target for
  tournament/backtest/walk-forward runs whenever it is connected — it frees server
  resources AND is inherently faster (stronger CPUs + GPU). Local server runs are
  acceptable only for small tests (<5-10 min). Provenance: 2026-09-14 GBPUSD
  tournament run took 2h13m pinned to one shared-cgroup core on the server; XAUUSD
  runs died silently inside openclaw-gateway.service (card c4b86732).
- **Prerequisite:** Ayumi checkout + venv + bars-only DuckDB staged on the node
  (container is ephemeral; needs a persistent volume or re-stage per batch).
- **GPU track (unblock-later):** once wired, evaluate GPU acceleration for
  vectorized backtests / parameter sweeps (Optuna `blend_optimizer`, tournament
  multi-symbol matrix) and ML training (`confidence_learner` RandomForest,
  Phase 2 blend-confidence validation). GPU warmup ~120s, ~30-50s/image-class
  workloads reported — realistic for batch backtest kernels only if they
  vectorize; sequential per-bar harness will NOT benefit without refactor.
- **Constraint:** workstation-class node — throttle concurrent jobs, no unattended
  fire-and-forget marathons without a resource cap.

## Strategy Candidate Pipeline (added 2026-09-14)

> Owner priority 2026-09-14: "my biggest concern is getting more potential strategies."

- **Pool A — unbenchmarked in-tree strategies (~17 classes):** the tournament's
  STRATEGY_CLASS_MAP currently registers only 2 (srmr_plus, bb_rsi_reversion) while
  `src/forex_bot/strategies/` holds ~19 ISignalStrategy classes (donchian_atr_trend_v2,
  dual_tf_squeeze_pro, killzone_momentum, london_breakout_retest, ttc_xauusd,
  volatility_regime_breakout, session_range_mr_ict_filtered, orb, ...). First lever:
  register these into the tournament and score them.
- **Pool B — strategy factory:** `docs/roadmaps/strategy-factory/` vision + implementation
  spec exist; systematic candidate generation is spec'd but not operational.
  **R&D hopper design approved (Owner, 2026-10-11) — phased build, metric-gated:**
  design at `docs/roadmaps/strategy-factory/rd-hopper-engine-design.md` (7 generators
  G1–G7, two-gate triage: auto-promote score ≥0.65 / human-gate 0.40–0.65 / kill <0.40;
  external ideas never auto-promote). Build proceeds in waves; wave exits are
  **metric gates, not calendar gates** (time only as a stale-no-output backstop):
  - **Wave 1 (7.5 SP):** brief schema + lint, six-dim scorer, G2 Regime-Gap, G5
    Forward-Test Anomaly. Calibration mode — zero auto-promotion enforced.
  - **W1→W2 gate (calibration exit):** scorer reproduces human good/bad ranking on
    the 10 hand-written `docs/edges/` briefs (≥80% rank agreement, no good/bad
    inversions); ≥20 machine briefs emitted with 100% lint pass; blind Ava+Satsuki
    review of 10 sampled briefs ≥50% "plausible enough to test". Backstop: if <5
    briefs emitted in 14 days, that's a blocker to fix, not a gate pass.
  - **Wave 2 (~9 SP):** G1 Postmortem, G6 Tournament Re-combiner, G4 ML-Gap + ML
    hand-off, auto-promotion gate (staging).
  - **W2→W3 gate:** every Wave-2 generator emits ≥1 brief/week for 2 consecutive
    weeks; auto-promote path fires end-to-end on staging with rate-limit proven;
    hopper_log.jsonl shows zero unexplained state transitions.
  - **Wave 3 (~12.5 SP):** G3 Confluence (needs correlation matrix), G7 External
    (human-gate only), node offload, crons, runbook, Rin-reviewed e2e smoke.
- **Gate:** all candidates enter live consideration only via tournament scorecard
  (FTMO columns) — 2026-09-14 GBPUSD leg disqualified both registered strategies
  on that symbol; the bar is the scorecard, not code existence.
- **External hypothesis input (2026-11-11):** TJ Stocks 2-year Substack review
  (370 posts) folded into candidate queue — futures-relevant items (regime gate,
  volume-confirmed breakout, pyramiding rule, exhaustion-exit overlay) at
  `docs/specs/tj-stocks-hypothesis-fold-2026-11-11.md`; full corpus at
  ava workspace `data/research/tj-stocks/hypothesis-pack.md`. Portfolio-lane items
  explicitly excluded from the futures tournament scorecard path.

---

## Living Status — 2026-11-21 (rev 11 addendum; Ava audit, evidence from live checks 15:0x UTC)

**LIVE STACK (all verified on primary-host this session):**
- cTrader broker running (PID 183958, ~13h) + wave5 paper demo on demo account ACCT_SLOT_A (PID 184399, ~13h, `config/engines/slot-a/demo-roster.yaml`, transport=broker via broker socket, 10 strategies enabled, auto_enable_cap 11).
- DuckDB writer running (PID 186714, `storage.market_duckdb_writer`, 6 symbols incl. BTCUSD/ETHUSD, TFs 5/15/30/60). DB 103MB @ `data/ayumi_market.duckdb`, WAL advancing (last 2026-11-21 05:10Z).
- cTrader credential probe cron ALIVE: daily 06:00Z, `verified_auth_ok` 3 days straight (2026-11-19/20/21) — **supersedes the 2026-11-16 env-doc claim "downloads pending cTrader OAuth"**.

**FACTORY STATE:** Wave-3 done 2026-11-17 (464 cells, 0 qualifiers; funnel `docs/reports/factory-wave3-funnel.md`). Waves 4–6 + paper-gate tally, quant research desk, qualifier auto-join merged on `main` through 2026-11-20 (HEAD `566c5b5f`). 10 paper-gate qualifiers (wave2+3) now trading live-demo since roster cut 2026-11-18.

**REPO HYGIENE ISSUES (open):**
1. Main checkout `/home/<user>/projects/Ayumi` is DETACHED at `6c7e3ad4` (2026-11-16) — 4 days behind local `main` (`566c5b5f`). The running services launched from this stale checkout. (HR60 violation.)
2. Uncommitted in-progress work on that checkout: wave-7 catalog + fanout hookup, hopper-engine design update, Dukascopy harvester fixes (0-indexed month URL bug + XAU price-scale fix), wave6 template/test edits — ~127 insertions across 5 files.
3. Untracked: demo-roster.yaml (should the roster be tracked?), `data/ayumi_market.lock`, 2 bqes2 dirs.
4. Stale worktrees: `/tmp/merge-7f28ef3c` (prunable), Ayumi-wt-bf48b0ca, Ayumi-wt-wave34, riko-ayumi-mid-hotfix.

**NEXT STEPS (recommended order):**
1. Land the wave-7 + harvester-fix work: worktree, BQES, merge to main (owner go needed if protected paths).
2. Restore main checkout to `main` (per HR60) once services can restart from updated code at a market-closed window; until then services stay on the detached old HEAD — note demo strategies are running, don't restart mid-week casually.
3. Decide ownership: track `demo-roster.yaml` in git.
4. Paper-demo checkpoint: after ≥2 weeks on demo (started ~2026-11-20), tally per-strategy PnL vs FTMO gates → pick FTMO challenge candidates.
5. Docs debt: env doc 2026-11-16 has stale OAuth claim (corrected above); master roadmap rev-10 "Current State" pre-dates waves 3–6 and live demo (this addendum supersedes).

*Addendum update 2026-11-21 ~17:1xZ (same session, step-2 closeout): card e0003f7b landed — harvester fixes merged e37e7233 (Rin APPROVE). Canonical checkout restored to main @ e37e7233 (was detached at 6c7e3ad4; WIP parked on branch park/6c7e3ad4-wip-2026-11-21; 314 colliding untracked files backed up to /home/<user>/projects/park-untracked-2026-11-21). Correction to the hygiene section above: live services do NOT run from the canonical checkout — they run as systemd user units (ayumi-engine, ayumi-ctrader-broker, ayumi-demo-roster, + credential-probe/duckdb-backup timers) with WorkingDirectory /home/<user>/services/ayumi-engine, a managed deploy lane (46 commits ahead, orchestrator-owned deploy commits). Next-step #1 and #2 above are DONE; remaining open items: demo-roster.yaml tracking decision, deploy-lane refresh to include e37e7233 at next deploy window, duckdb-backup timer flagged STAGED in unit description but active (verify soak closure), paper-demo tally after ~2 weeks.*
