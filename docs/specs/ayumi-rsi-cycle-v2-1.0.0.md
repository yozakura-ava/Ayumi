# Ayumi RSI Cycle v2 — Golden Spec

```yaml
spec_version: 1.0.0
supersedes: docs/specs/ayumi-rsi-cycle-v2-draft.md
consumed_by: []
project: rsi-cycle-v2
origin_tree: data/sprint-plans/2026-11-23-rsi-cycle-v2-grilling.json   # workspace repo
discovery: data/sprint-plans/2026-11-23-rsi-cycle-v2-genesis-discovery.json
status: DRAFT — pending council challenge, readiness scoring, owner approval
```

**Origin anchors.** Owner 2026-11-23 15:45Z (analyze failures for collaborative evidence; more strategy styles; confluence markers to weed out bad trades; failure→winning; meta-analyze our process; counter the LLM-average failure mode; measurable progression). Owner 15:49Z (option 3 — full restructure; "critical component… do it right"). Owner 15:53Z (tier C shortly after core; roster freeze approved; full Genesis protocol ordered). Owner 16:02Z via ask_user (Q1 coverage-audited exact replay; Q2 meta-test kill-line N=3).

---

## 1. Objectives & success definition

**Objective.** Restructure the RSI research loop from grid-spray-and-report to analyze-first: every factory outcome — especially failures — becomes feature-tagged evidence; hypotheses are generated from mined, adversarial, style-lens, and external sources under anti-average discipline; confluence filters compose to convert failing families toward viability; and the loop demonstrably gets smarter over time.

**Success definition (checkable, in order of weight):**
- S1. First retro-mining run produces a coverage-honest loser/survivor profile report over the replayable subset of the ~1,058 past cells, and ≥1 mined hypothesis enters pre-registered testing.
- S2. Within the first 3 v2 cycles, ≥1 family cell is **converted** (OOS expectancy negative→positive under a filter stack, floors intact, ≥30 OOS trades) — or the honest failure to do so is reported with diagnosis.
- S3. Meta-test verdict by end of cycle 3: MINED-hypothesis survival rate vs consensus-prior survival rate is reported; if MINED ≤ prior, the approach is re-decided with Owner (Q2, N=3).
- S4. Every v2 cycle auto-emits the progression scorecard (qualifiers/100 cells, conversions, corpse-coverage %, findings promoted, compute spent).

## 2. Scope / non-goals

**In scope:** the five v2 stages (mining, backlog, filter lab, style lenses, scorecard), the v2 runner integration, retroactive replay tooling, Desk wiring, tier C feed enablement shortly after core.

**Non-goals (load-bearing):**
- No changes to the evaluation chain, cost model, factory fanout machinery, or BQES admission — proven sound (positive-control CHAIN-PASS) and untouched.
- No live/demo promotion path changes; Owner-owned floors and gates are immutable from the build side.
- No new market-data vendors; features must be computable from existing bars + spread tables (carry legs explicitly data-blocked).
- No parameter re-tuning inside filter composition (filters remove trades only).
- Not fixing the order-path bug (card 3eb20a89, separate urgent lane) — v2 validates on historical holdouts and is not blocked by it.

## 3. Functional requirements

| REQ | Requirement | Origin |
|---|---|---|
| RSI2-1 | **Per-trade emission.** The v2 runner records every trade (entry/exit ts, side, outcome R, MFE/MAE, cell identity) to durable per-trade artifacts. Aggregates-only storage is a spec breach. | R1 (negative finding: no per-trade records exist today) |
| RSI2-2 | **B0 coverage audit (read-only).** Enumerate all past candidate cells; classify each exactly-replayable / approximate / lost, citing the recorded freeze (run_config_md5, seeds, anchors). Output: coverage manifest. | Q1 + R5 deferral |
| RSI2-3 | **Retro replay.** Deterministically re-run exactly-replayable cells to regenerate trade lists; never approximate silently; coverage % published with every mined report. | Q1 (Owner) |
| RSI2-4 | **Trade Feature Table (TFT).** One row per trade with entry-context features: session, day-of-week, entry hour, ATR(14) tercile, ATR-vs-SMA20(ATR), spread percentile, HTF alignment (200EMA H1 + slope), VWAP-255 premium/discount side+distance, RSI state, ADX level+direction, consecutive-direction streak. Serves mining and filter lab (one build, two consumers). | intent 15:45Z; R2 (feasibility confirmed) |
| RSI2-5 | **Mining job.** Aggregate TFT outcomes by feature splits; minimum cohort ≥30 trades/split, ≥100/cohort; H1/H2 temporal-stability flag on every split; permutation context available on demand. Output: ranked loser/survivor profile + candidate anomalies pushed to the backlog **with provenance** (cells, windows, counts). Mining is hypothesis-generation only — nothing mined touches config directly. | intent 15:45Z ("collaborative evidence") |
| RSI2-6 | **Backlog v2.** Hypotheses carry source class (MINED / ADVERSARIAL / STYLE-LENS / EXTERNAL / OWNER), tuple-novelty gate vs historical set (factor × direction × symbol × TF × mechanism), consensus-prior flag requiring explicit "why here, why now", and per-cycle diversity quotas (≤30% one source class, ≤30% one factor family). Pre-registration enforced at intake; verdicts write back to findings-ledger v2 schema (additive: source class, novelty id, conversion links). | intent 15:45Z (LLM-average); R4 |
| RSI2-7 | **Filter lab.** Composable predicates evaluated over the TFT. Greedy forward selection: rank mined filters by after-cost IS expectancy improvement, add best, verify fresh-holdout stability (direction-stable, ≥30 trades, floor-hash intact), iterate; composition depth ≤3; every intermediate logged. Filters may only REMOVE trades; inert filter stacks are loudly reported. **Conversion** = OOS expectancy flips negative→positive with floors intact — tracked as a first-class finding with before/after evidence. | intent 15:45Z ("weed out bad trades… failure to winning") |
| RSI2-8 | **Style-lens templates (6).** Cross-sectional FX (carry legs marked data-blocked, never price-proxied silently), regime switching, volatility structure, session/microstructure, stat-arb pairs, seasonal/calendar with multiple-testing guards. Each lens rides the same admission + floors + pre-registration. | intent 15:45Z ("more strategy styles") |
| RSI2-9 | **Progression scorecard.** Auto-emitted per cycle: qualifiers/100 cells; MINED-vs-prior survival rates (the meta-test); conversions; corpse-coverage %; findings promoted to STABLE-CONFIRMED; compute spent. Kill-line: if MINED ≤ prior at end of cycle 3 → flagged, re-decide with Owner (Q2, N=3). Quarterly process retro. | intent 15:45Z ("getting better and better"); Q2 |
| RSI2-10 | **v1 baseline reproduction.** v2 harness reproduces v1's recorded baseline cells EXACTLY (0-tolerance regression guard, cycle-5 pattern). Regression is a per-cycle gate, not a one-off. | inferred — engineering necessity (determinism precedent); **owed to council challenge** |
| RSI2-11 | **Tier C enablement** (external digest feeds) lands shortly after the core (B1–B3+B5) — staged as its own wave, not deferred indefinitely. | intent 15:53Z |
| RSI2-12 | **Roster freeze.** Demo-roster auto-enable stays capped at 11 with no new auto-enables until the first v2 cycle report; lift is Owner's call on that report. | intent 15:53Z |
| RSI2-13 | **Governance unchanged.** Proposals-only autonomy; Owner owns R:R floor (1.5), go/no-go gates, windows/D1, promotions. Fail-loud over silent fallback in all new paths (incl. data admission). | v1 spec chain; intent 15:49Z ("do it right") |

## 4. Non-functional requirements

- **NFR-1 Determinism:** identical inputs+envs → byte-identical trade records (extends v1's inert-identity discipline to per-trade artifacts).
- **NFR-2 Resource discipline:** all re-runs under factory spec 6.2 caps (nice 19, 600s/cell ceiling, DuckDB threads=1 + memory shim); retro replay ≤1 working day wall-clock at ≤6 workers.
- **NFR-3 Auditability:** every mined claim cites cells+windows+counts; every backlog entry cites its source node; every conversion cites before/after artifacts.

## 5. Architecture + rationale

```mermaid
flowchart LR
  Desk[Desk backlog v2\nsource classes + novelty gate] -->|hypotheses| Factory[Factory / RSI cycles\n(pre-registration, floors)]
  Factory -->|per-trade records| TFT[Trade Feature Table]
  TFT --> Mine[Stage 1 corpse mining\nloser/survivor profiles]
  Mine -->|mined anomalies| Desk
  TFT --> Lab[Stage 3 filter lab\ncomposition <=3, remove-only]
  Lab -->|conversions| Ledger[findings ledger v2]
  Factory --> Score[Stage 5 progression scorecard\nmeta-test N=3]
  Mine --> Score
```

**Rationale (the part that survives):** one feature table feeds two consumers (mining + filters) so evidence and validation share a single source of truth. Filters-remove-only keeps composition from becoming hidden optimization. The scorecard's meta-test makes "are we getting smarter" an empirical question with a kill-line, not a feeling. Novelty+quotas attack the LLM-average failure at intake, where it is cheapest to stop.

## 6. Interfaces, integrations, data

| Dependency | Owner | Note |
|---|---|---|
| Deep CSV exports (`data/exports/market_bars_deep`) | Ayumi data lane | filename-mismatch defect fixed under existing debt card before B1 depends on it |
| DuckDB live history | ayumi-engine (writer) | read via documented copy-then-read; never touch live writer |
| Spread tables (`data/spreads/`) | Ayumi data lane | M30 gaps: lane-local M15 fallback per proven precedent, provenance-cited |
| Research Desk (built 2026-11-21) | Ava | backlog schema extends additively; adversarial review reused |
| Findings ledger v1 | Ava | schema v2 additive, retest clock preserved |
| Carry rate data | — | **data-blocked**; cross-sectional lens runs momentum-only until sourced |

## 7. Implementation strategy (vertical slices, each independently runnable)

| # | Slice | Depends | Proves |
|---|---|---|---|
| B0 | Coverage audit (read-only manifest) | — | how much of the corpse pile is minable |
| B1 | Per-trade emission + replay runner + TFT builder | B0 | RSI2-1..4; retro-mining milestone S1 becomes reachable |
| B2 | Mining job + backlog v2 intake | B1 | RSI2-5..6; first mined hypotheses enter pre-registration |
| B3 | Filter lab + conversion tracking | B1 | RSI2-7; S2 conversions measurable |
| B4 | Style-lens templates (regime first, then fan) | B2 | RSI2-8 |
| B5 | Scorecard + meta-test | B1 | RSI2-9; S3/S4 |
| B6 | v2 runner integration + v1 exact-reproduction gate | B1–B3 | RSI2-10 |
| B7 | Tier C external feeds | B5 | RSI2-11 ("shortly after core") |

Sizing estimate ~18–22 SP → decompose to ≤3 SP cards at HR38 sprint planning.

## 8. Edge cases & failure/recovery

- **Replay mismatch** (regenerated trades ≠ recorded aggregates): halt that cell, quarantine, defect card — never mix approximate rows into the TFT silently (RSI2-3).
- **Mining produces no split above minimums:** report honestly ("corpse pile too homogeneous"); scope pivots to forward-emitted trades; not a failure of the harness.
- **Meta-test fails at N=3:** scorecard flags; approach re-decided with Owner; all infrastructure (TFT, emission, scorecard) retains value for whatever replaces the thesis.
- **Data admission failures** (CSV mismatch, lock contention): fail-loud, retry-on-next-tick pattern per documented precedent; no silent CSV fallbacks.
- **Filter lab overfit signal** (conversions that die on the next fresh holdout): tracked as findings with a conversion-mortality rate on the scorecard — mortality rate rising is itself the overfit alarm.

## 9. Test strategy & acceptance criteria

- **Unit:** TFT feature computation against hand-computed fixtures; novelty-gate tuple logic; filter remove-only invariant (a filter that alters entry prices/params fails the test).
- **Determinism:** byte-identical replay on re-run of the same cell (NFR-1); v1 baseline 0-tolerance regression (RSI2-10) as a per-cycle gate.
- **Integration:** B1 end-to-end on one historical wave slice: replay → TFT → one mined report with coverage %.
- **Statistical:** minimum-cohort and H1/H2 guards verified by property tests on synthetic TFTs.
- **Owner-verifiable (explicitly not machine-testable):** S3 meta-test verdict review; roster-freeze lift; tier C timing confirmation.

## 10. Assumptions ledger

| # | Assumption | Status |
|---|---|---|
| A1 | Trade-level reconstruction via deterministic replay is achievable for a material subset of past cells | **open** — B0 answers it; cycle-5 precedent makes it likely |
| A2 | Compute envelope holds (~19–30s/cell M15) | resolved (R3, artifact-timed) |
| A3 | Feature inputs all available from existing data | resolved (R2), carry exception marked data-blocked |
| A4 | Mined splits will clear minimums often enough to feed the backlog | **open** — the first mining run is the test (S1) |
| A5 | Filter depth ≤3 bounds overfit adequately under H1/H2 + permutation guards | **open** — monitored via conversion-mortality rate |

## 11. Open questions

None blocking. (A1/A4/A5 are tracked empirical unknowns with named resolution mechanisms — B0, S1, mortality rate — not open design questions.)
