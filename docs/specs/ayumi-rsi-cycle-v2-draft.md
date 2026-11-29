# Ayumi RSI Cycle v2 — Analyze-First Loop (DRAFT for owner review)

**Card:** 260de0f4-fc70-4920-90fa-efe91f5e0a06 · **Owner decision:** Owner 2026-11-23 15:49Z (option 3 — full restructure)
**Status:** DRAFT — not approved, nothing builds until owner sign-off + HR38 sprint plan.
**Predecessor:** `ayumi-rsi-v1-stage-b-draft.md` (v1 contract: honest-evidence floors, capturable-reward, proposals-only autonomy — ALL preserved).

---

## 0. Why v2 (the thesis, in one paragraph)

v1 threw parameter grids at the market and honestly reported that nothing survived (1,058 cells, 0 FTMO qualifiers, 96%+ tier-0 kill). The evaluation chain is proven sound (positive-control CHAIN-PASS, 2026-11). The failure is upstream: hypothesis generation regresses to consensus priors (the LLM-average trap), kills are treated as verdicts rather than evidence, and filters are tested one gate at a time instead of composed. v2 inverts the loop: **every trade the factory ever took becomes a feature-tagged observation; hypotheses come from mining those observations (plus adversarial and external sources), not from textbook defaults; filters compose; and the loop measures whether it is getting smarter.**

## 1. Non-negotiables (carried from v1, unchanged)

1. Proposals-only autonomy: nothing applies to live config; Owner owns R:R floor (1.5), go/no-go gates, window/D1 rules, and any promotion to demo/live.
2. Honest-evidence bar: absolute floors (OOS expectancy > 0, capturable R:R ≥ floor, ≥30 OOS trades), permutation context, floor version-hash discipline.
3. Determinism + reproducibility: pinned envs, docker runner lineage, inert-parameter guards, 0-tolerance baseline regression each cycle.
4. Retest clock on every finding (Owner 2026-11-17); findings ledger is the durable record.
5. Fail-loud over silent fallback everywhere (incl. data admission).

## 2. Architecture — five stages

```
[Desk backlog v2]──hypotheses──▶[Factory/RSI cycles]──kills+survivors──▶[Stage 1: Corpse Mining]
      ▲                                  │                                     │ loser profiles,
      │                                  │                                     ▼ mined anomalies
      │                            [Stage 3: Filter Lab]◀──features──[Trade Feature Table]
      │                                  │ composed filters                     ▲
      └──mined/adversarial/external──────┘ conversions, findings               │
                                                                           [Stage 5: Progression
                                                                            Metrics & Meta-Retro]
```

### Stage 1 — Corpse Mining (failure analytics)

- **Trade Feature Table (TFT):** one row per trade across ALL cells (killed + surviving, retroactive to wave-1). Columns: cell/family/symbol/TF, entry/exit times, side, outcome R, MFE/MAE, plus context features computed at entry: session (Asia/London/NY), day-of-week, entry hour, ATR(14) tercile, ATR-vs-SMA20(ATR) state, spread percentile (per-symbol table), HTF alignment state (200EMA H1 + slope), VWAP-255 premium/discount side + distance, RSI state, ADX level+direction, consecutive same-direction streak, distance from prior swing, post-news flag when derivable. All features computable from existing bar data + spread tables — no new data dependencies.
- **Mining job (per wave + on-demand):** aggregate outcomes by feature splits; rank splits by after-cost expectancy delta with minimum-cell counts (≥30 trades per split, ≥100 per cohort); flag splits stable across H1/H2 temporal split (fragility guard, F-kn22-001 lesson). Output = **loser/survivor profile report** + candidate anomalies pushed to the Desk backlog with provenance (cells, windows, counts).
- **Discipline:** mining is hypothesis-generation only. Nothing mined touches config directly. Every mined hypothesis enters the same pre-registration path as any other.
- **Retroactive first run is a milestone:** mine the existing ~1,058 cells before building anything else — this validates or kills the v2 thesis with data we already own.

### Stage 2 — Hypothesis Backlog v2 (anti-average generation)

- Every hypothesis carries a **source class**: `MINED` (Stage 1), `ADVERSARIAL` (structured attacks on our own assumptions — "what would make this false"), `STYLE-LENS` (six quant-school lenses below), `EXTERNAL` (SSRN/blog digest, tier C when enabled), `OWNER` (Owner).
- **Novelty gate:** cheap tuple-novelty vs the historical hypothesis set (factor × direction × symbol × TF × mechanism); a hypothesis that duplicates a prior test is auto-rejected at intake. Consensus-prior hypotheses (textbook defaults: RSI oversold longs, generic MA crosses) require an explicit "why here, why now" justification or are deprioritized.
- **Diversity quotas per cycle:** ≤30% of tested hypotheses from any one source class; ≤30% from one factor family. Prevents the killzone/ADX monoculture that v1 drifted into.
- **Pre-registration enforced:** gates, windows, floors frozen at intake; verdicts write back to the findings ledger v2 schema (adds: source class, novelty id, conversion links).

### Stage 3 — Filter Lab (confluence composition)

- Reframes filters from serial single gates to **composable predicates evaluated over the TFT** (same infra as Stage 1 — one build, two consumers).
- **Greedy forward composition with holdout discipline:** start from a family baseline; rank mined filters by after-cost IS expectancy improvement; add best; verify stability on fresh holdout (direction-stable, trade floor ≥30, floor-hash intact); iterate. Cap composition depth at 3 filters per cell to bound the search; log every intermediate so overfitting is auditable.
- **Hard guard:** composition may only REMOVE trades (filters), never re-tune strategy params — no optimization smuggling. Inert-parameter guard extended to filter stacks (a filter that removes zero trades is loudly reported, not silently kept).
- **Conversion metric (Owner's thesis, made concrete):** a family cell is *converted* when OOS expectancy flips negative→positive under a filter stack with all floors intact. Conversions are first-class findings with before/after evidence.

### Stage 4 — Style-Lens Expansion (Desk cycles)

Six lenses, each a cycle template on the same admission/floors:
1. **Cross-sectional FX** (AQR-style): rank-and-trade across our 4 FX symbols (momentum/carry-proxy with available data). *Data note: true carry needs rate data — mark carry legs data-blocked, do not fake with price proxies silently.*
2. **Regime switching:** discrete state machines on vol/trend (HMM optional, start simple); v1's A1 gate becomes the trivial case.
3. **Volatility structure:** ATR term-structure, vol-of-vol, squeeze regimes (sq-vol family extends here).
4. **Session/microstructure:** killzones, session-open behavior, spread dynamics (v1's strongest existing thread).
5. **Stat-arb pairs:** EURUSD/GBPUSD (and USDJPY cross-structure) cointegration/spread reversion — multi-symbol data already in DuckDB.
6. **Seasonal/calendar:** month-of-year, day-of-week effects with multiple-testing guards.

### Stage 5 — Progression Metrics & Meta-Retro (are we getting better?)

- Per-cycle scorecard (auto-emitted, appended to ledger): qualifiers per 100 cells; **mined-vs-prior hypothesis survival rate** (the meta-test of the v2 thesis — if MINED hypotheses don't out-survive consensus priors within 3 cycles, that is itself a finding we report to Owner); filter conversion count; corpse-coverage % (share of killed-cell trades that entered the TFT); findings promoted to STABLE-CONFIRMED; compute spent.
- Quarterly process retro: where compute went, what it bought, what we stopped doing.

## 3. Build order inside the v2 sprint (dependency-ranked)

| # | Deliverable | Depends on | Notes |
|---|---|---|---|
| B1 | Trade Feature Table + corpse aggregator | — | Retro-mines waves 1–3 immediately; validates thesis |
| B2 | Filter Lab (composition runner + guards) | B1 | Runs on existing families first |
| B3 | Backlog v2 schema + intake/novelty/diversity | — | Parallel with B1/B2; Desk wiring |
| B4 | Style-lens cycle templates (6) | B3 | One template first (regime), then fan |
| B5 | Progression scorecard + meta-retro | B1 | Emits from first v2 cycle onward |
| B6 | Cycle runner v2 integration + regression vs v1 baselines | B1–B3 | v1 baselines must reproduce EXACTLY under v2 harness |

Sizing estimate: ~18–22 SP total → decompose into ≤3 SP cards at sprint planning; multi-wave execution expected. All builds through BQES; research cards through Satsuki lane where applicable.

## 4. Risks (ranked, with mitigations)

1. **Mining overfits noise** (the v2-native failure mode) → minimum split counts, H1/H2 stability, permutation context on mined splits, and the conversion bar stays the absolute floor, never relative delta.
2. **Scope sprawl** (five stages, six lenses) → B1+B2+B5 are the thesis-critical core; style lenses can stagger after B3 without redesign.
3. **Data-path defects resurface** (single-writer lock, CSV mismatches) → B1 reads from per-job DB copies / deep CSVs with loud admission checks; loader defects fixed under existing debt cards first.
4. **Paper-gate evidence gap** (bug 3eb20a89) → Filter Lab validates on historical holdouts (not the demo roster), so v2 build is NOT blocked by the order-path bug; but conversion → promotion evidence needs it fixed.

## 5. What is explicitly NOT changing

Factory fanout machinery, cost model, evaluation chain, BQES admission, demo/live promotion rules, Owner-owned floors, ANONYMITY and repo hygiene rules. v1's cycle reports remain the baseline anchor set; v2 runner must reproduce them exactly (B6).

## 6. Open questions for owner (non-blocking for spec approval)

1. Tier C (external digest feeds) — enable now or after B1–B3 land? *(Recommend: after.)*
2. Should the demo roster's auto-enable cap stay at 11 during v2, or hold paper promotions until conversions clear the filter lab? *(Recommend: hold at 11, no new auto-enables until first v2 cycle reports.)*
