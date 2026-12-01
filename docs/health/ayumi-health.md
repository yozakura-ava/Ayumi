# Project Health Evaluation: Ayumi Trading Bot

> **HISTORICAL snapshot (2026-07-27)** — kept for the record. Current live
> status: `docs/roadmaps/status-2026-12-01.md` and the master roadmap (rev 11).

**Evaluated:** 2026-07-27 14:31 EDT  
**Evaluator:** Manami (Learning & Evaluation Manager)  
**Prior Score:** 50/100 (Jul 23)  
**Current Score:** 48/100 (↓2)

---

## Current Status

**Forward test:** RUNNING (PID 311034, uptime 2d 20h, XAUUSD Killzone Momentum --live)  
**Balance:** $10,114.45 (equity snapshot updated 14:29 EDT today)  
**Prior balance:** $10,114.45 (no change — zero trades executed)

### NEW FINDING: Signal Stats Writer Stale 10 Days

The `signal_stats_writer_heartbeat.json` shows **CRASHED** status since Jul 16. The watchdog detected the stall (832 min stale), restarted the writer, but `signal_stats.jsonl` has not been updated since **Jul 17 15:46 UTC** — 10 days ago. The writer may have re-stalled after the restart.

**Impact:** While the forward test itself runs and produces equity snapshots, we have zero visibility into signal evaluation pipeline output. The recommendations.jsonl has also not been written to since Jul 9 (18 days). We are blind to whether the Killzone Momentum strategy is even evaluating signals.

**Prior day data:** 0 Killzone signals in recommendations.jsonl (confirmed via grep). The 75+ day zero-signal dry spell continues.

### Killzone Root Cause Status
- Satsuki delivered root-cause brief (Jul 27): `min_bars_for_evaluation` gate at engine line 2225 skips strategy before any counter increments
- 5 instrumentation counters specified, build spec ready for Tsubaki
- **Still unblocked** — no card claimed for implementation

### Watchdog Health
- `ayumi_watchdog.py` running (PID 3593942, since Jul 23)
- Last alert: Jul 16 HIGH (signal stats staleness)

## Score Breakdown

| Metric | Score | Change | Notes |
|--------|-------|--------|-------|
| Progress velocity | 15 | -5 | No cards claimed. Instrumentation spec delivered but unbuilt. Signal stats writer broken 10 days. |
| Blocker severity | 12 | -3 | Ava offline blocks all approvals. Signal stats writer adds new operational failure. |
| Roadmap quality | 8 | = | 43+ days stale. Does not reflect Killzone failure or signal stats stall. |
| North-Star alignment | 62 | -3 | Primary revenue path non-functional. Infrastructure ready but no strategy output. |
| **Composite** | **48** | **-2** | **Signal stats writer stall + continued zero signals. Declining slowly.** |

## What Changed Since Last Evaluation

1. **NEW: Signal stats writer broken 10 days** — recommendations.jsonl stale 18 days. Blind to strategy evaluation.
2. **Satsuki delivered Killzone root cause** — `min_bars_for_evaluation` gate identified. Instrumentation spec ready.
3. **Forward test still produces equity snapshots** — process stable, balance unchanged.
4. **Ava still offline Day 10+** — all decision gates frozen.

## Recommendations

1. **P0 — Owner-direct: Fix signal stats writer.** The watchdog restart on Jul 16 didn't hold. The writer is re-stalled. This is a 10-day blind spot on the primary revenue path. Kaori or Tsubaki could diagnose if authorized.
2. **P0 — Authorize Killzone instrumentation build.** Satsuki's spec is ready. Tsubaki/Riko have capacity (0 claimable work). Only Owner's authorization is needed.
3. **P1 — Refresh roadmap.** 43+ days stale. Does not reflect current reality.
4. **P1 — Strategy review decision.** 76+ days of zero signals. Is Killzone Momentum viable, or does it need parameter adjustment?

## Risk Assessment

- **Revenue impact:** CRITICAL — primary revenue path non-functional AND blind to signal pipeline output
- **Goodhart risk:** LOW — no metrics to game; problem is absence of data
- **Urgency:** HIGH — every day of blindness is a day of unmeasurable strategy performance

---

*This evaluation is advisory. Actions require Owner or council approval. Ava is currently offline (Day 10).*

## Audit 2026-10-13 — YELLOW (degraded vs 09-30)
Engine healthy (service up since 10-12 21:56 UTC, authenticated, ticks current, FTMO green +0.98%/DD 1.6%). Degraded on: tournament gate still inoperative (matrix BLOCKED on pytz bug c38d59da, no verdict memo, H1-only evidence), strategy lane silent since 10-06, main 7 commits unpushed, timescaledb/redis exited ~91d, next-sprint directive unfulfilled 7d. Full report: /root/.openclaw/workspace/docs/audits/ayumi-audit-2026-10-13.md

### Resolution update (same day, 15:30 EDT)
- **Tournament gate: UNBLOCKED.** pytz "bug" was a false premise (stale decoy code copy); real runtime on node verified healthy (smoke TOURNAMENT_OK). Cards c38d59da and 05fa0065 closed as superseded.
- **Sprint E dispatched** (fulfills the 10-06 next-sprint directive): gate 2 cost reconciliation MERGED to main `eb08e0e7` (Rin APPROVE, 0 MEDIUM+); statistical pass (82b40a95) and 17×5 matrix + FTMO verdict memo (37078a83) queued.
- Still open: main push backlog, timescaledb/redis decision, strategy-lane silence. Yellow → trending GREEN on the tournament axis once the verdict memo lands.

## Audit sync — 2026-10-14 (focused: factory / confidence / tournament)

**Verdict: YELLOW** — factory + statistical machinery healthy and complete (Sprint C verified end-to-end, 0 unpushed, targeted tests green except documented pre-existing); pytz premise falsified; G3 host↔node parity PASS; DSR/BH-FDR wired (gate 6). GO-verdict chain still blocked: G4 node-exec fallback (finding 65170da3) + DSR series persistence missing; 6/6 scorecards H1-only; no verdict memo ever produced; 3 tournament tests red on clean HEAD (fixture/default drift after 4825ffe7). Confidence package (signal-time, 173 tests green) unwired from tournament — design decision pending (grilling 2026-10-14). Full report: /root/.openclaw/workspace/docs/audits/ayumi-audit-2026-10-14.md

---
## Audit 2026-10-24 — Verdict YELLOW
{verdict: YELLOW, lane: focused 5-lane swarm (cards/code/docs/ops/grillings) + Genesis readback, lanes_covered: [workboard-cards, code, docs, ops, grillings-registry-mc], as_of: 2026-10-24T20:30:00Z}

Build lane real and advancing (Cabal gate built+ratified, 10-14 red tests fixed, node-exec fixed, verdict memo exists) but: GO-verdict chain still blocked (DSR/sizing/cost-wiring), infra rot worsening (TimescaleDB unhealthy, no backup since 2026-05-18), main 21 commits unpushed, Sprint E matrix card 37078a83 vanished from board, primary lane stalled since 10-14 (no I-cards cut). Full report: docs/audits/ayumi-audit-2026-10-24.md (workspace). Confidence: HIGH ~85-90% (EBIPP §14).

2026-11-17: Dec-1 machine assembled — tournament-local live (owner caps), DuckDB single live
store, RSI 4x/daily + retest clock + findings ledger, 1,058 candidates banked, two-tier gate
ruled (paper 2/5+costs+20/mo; FTMO strict), deep H1 2020+ derived (25k/32k/19k bars), H4
deriving, cTrader vault/gatekeeper/demo chain mid-build for Wednesday paper deployment.
Edge is the constraint, not infrastructure.
