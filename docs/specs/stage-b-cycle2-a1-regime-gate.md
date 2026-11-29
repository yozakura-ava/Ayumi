# Stage-B Cycle 2 — Spec A1: Regime Gate Overlay on the Existing Strategy Pool

- **Status:** DRAFT — pending Rin review. No commit without rin/approved (card 3329749a constraint). Merge is additionally deferred behind the sprint 2026-11-13-data-engine-recovery merge hold.
- **Spec ID:** stage-b-cycle2-a1-regime-gate | Drafted 2026-11-13 by Satsuki (research lane) per dispatch manifest; priority 1 of the cycle-2 TJ-fold specs.
- **Provenance:** TJ Stocks fold item A1 (docs/specs/tj-stocks-hypothesis-fold-2026-11-11.md, commit 6519940c); queued as next-cycle priority in ayumi-rsi-v1-stage-b-draft.md §9. Owner ruled A1 the first candidate ("cheapest to test, largest expected PF impact on existing strategies").

## 1. Objective

Define a **regime gate** that overlays the existing merged strategy pool and blocks
new entries outside favorable regimes, and define the **gate-on/off backtest
comparison protocol** (profit factor and max drawdown as the headline metrics) that
decides whether the gate earns a proposal under the ratified Cabal bar. The gate is
an entry filter only: it must not alter exits, sizing, or management of open
positions.

## 2. Gate mechanism

The gate is a boolean, evaluated per instrument at every candidate entry decision.
All inputs are **point-in-time** (computed only from bars fully closed at decision
time). Gate OPEN requires ALL of:

1. **Trend component:** for long candidates, last closed H1 close > SMA(200) on H1;
   for short candidates, last closed H1 close < SMA(200) on H1. (Fold source:
   "instrument above its 200-period MA"; mirrored symmetrically for shorts.)
2. **Expansion component:** ATR(14) on H1 > SMA(ATR(14), 100) on H1, both computed
   on closed bars ("ATR-expansion regime active").
3. **Volatility-extreme component (VIX proxy):** the instrument's realized-vol
   percentile must not be extreme. Default proxy (works without an external VIX
   feed): annualized close-to-close realized volatility of H1 closes over the
   trailing 21 days, ranked against the trailing 252-day distribution of the same
   statistic; gate requires percentile ≤ 80 (declared default, IS knob). If a
   point-in-time VIX index feed exists in the market-data store, direct VIX with a
   declared ceiling is the preferred proxy; the feed used must be named in the
   evidence pack.

**Evaluation timeframe:** gate components compute on H1 for all pool strategies
(fold source: "gate on/off PF comparison, M15+H1"); M15-entry strategies are
evaluated with the same H1 gate. A gate-computed-on-entry-timeframe variant is a
permitted IS knob cell only.

**Overlay semantics:** gate CLOSED blocks new entries only. Open positions keep
their existing exits and management untouched. Gate-state changes never force
flattening. Flattening-on-gate-close is out of scope for this cycle.

**Parameters:** every threshold (SMA length 200, ATR 14/100, vol window 21/252,
percentile ceiling 80, any VIX feed ceiling) is declared before any OOS run and
hash-recorded in the evidence pack (ratified bar REQ-2.3: no post-hoc thresholds).
Knob exploration happens on IS only (§10.1 windows).

## 3. Gate-on/off backtest comparison protocol

- **Windows (ayumi-rsi-v1-stage-b-draft.md §10.1):** IS = 2024-09-06..2026-03-31;
  OOS = the current fresh holdout 2026-10-28..last complete bar. The retired
  2026-04-01..2026-10-27 window MUST NOT be used as evidence. Purge/embargo ≥ 1
  week per §10.1.
- **Baselines:** every included pool strategy is re-run gate-OFF and gate-ON on the
  **new** holdout; comparisons against numbers produced on any other window are
  invalid (§10.1 baseline re-run rule).
- **Paired comparison:** identical entries, sizing, exits, cost model, and bar grid
  in both arms; the only difference is the gate.
- **Metrics:** per strategy family and pool-aggregate — OOS profit factor (dPF =
  gate-on PF − gate-off PF), OOS max drawdown on the closed-trade equity curve at
  the shared bar grid (gate-on MDD vs gate-off MDD), OOS delta expectancy in R
  (dExp), OOS trade counts, gate-open bar fraction on IS and OOS.
- **Qualifying families:** a family qualifies only if its gated OOS trade count
  ≥ 30 (ratified bar item 2). Sub-30 families are reported for context and cannot
  individually qualify.
- **Tournament deferral (Owner, 2026-11-13):** DEFERRED. No step in this protocol
  depends on tournament scorecard availability; all metrics come from the repo
  harness with a full evidence pack (ratified bar item 4). When the tournament is
  restored, a scorecard run becomes an additional pre-merge gate for this proposal.
  The point-in-time data requirement is NOT deferred and applies to every gate
  input.

## 4. Acceptance criteria

Each criterion states how to verify it. HR5 applies: targeted checks only, no
full-suite runs.

1. **AC1 — Point-in-time gate inputs.** Every gate input is computable from bars
   closed at decision time; no lookahead in any component. *Verify:* targeted
   shifted-bar replay check on a 2-week sample window per included instrument
   (gate decisions must be identical when recomputed from truncated history) plus
   reviewer code-read; assertion script referenced in the evidence pack.
2. **AC2 — PF does not regress OOS.** dPF ≥ 0 for the pool aggregate and for every
   qualifying family. *Verify:* comparison table (gate-on vs re-run gate-off
   baseline, new holdout) in the evidence pack.
3. **AC3 — Drawdown does not worsen OOS.** Gate-on OOS MDD ≤ gate-off OOS MDD for
   the pool aggregate. *Verify:* MDD figures from the same equity-curve extraction
   in both arms, stated with the bar grid used.
4. **AC4 — Expectancy bar.** OOS dExp ≥ +0.10 R for every qualifying family
   (ratified bar item 1). *Verify:* dExp in the evidence pack metric vector, vs the
   same-window re-run baseline.
5. **AC5 — Trade-count floor.** ≥ 30 gated OOS trades for at least one qualifying
   family, and pool-aggregate gated OOS trades ≥ 30. *Verify:* trade counts per
   family and aggregate in the evidence pack.
6. **AC6 — Non-degenerate gate.** Gate-open bar fraction ≥ 30% on IS. *Verify:*
   open-fraction statistic per instrument in the evidence pack.
7. **AC7 — Declared parameters.** All gate parameters declared pre-OOS with a
   recorded hash; pack contents match the hash. *Verify:* parameter manifest hash
   in the pack recomputed by the reviewer.

## 5. Rejection conditions

- **R1:** any gate input is not point-in-time (e.g., VIX or realized-vol series
  misaligned with instrument bars, partial-bar reads) → reject.
- **R2:** pool-aggregate OOS dPF < 0 → reject.
- **R3:** pool-aggregate OOS MDD worsens vs gate-off → reject (drawdown reduction
  is the gate's purpose).
- **R4:** no family and not even the pool aggregate reach 30 gated OOS trades →
  reject as insufficient evidence.
- **R5:** gate-open fraction < 30% on IS → one IS-only retune permitted; a second
  failure → reject for this cycle.
- **R6:** any threshold traceable to holdout statistics → reject and flag under
  REQ-2.3 (no post-hoc thresholds).
- **R7:** baseline numbers compared across different windows (violating §10.1) →
  reject the evidence pack as invalid.

## 6. References

- docs/specs/tj-stocks-hypothesis-fold-2026-11-11.md — item A1 row (commit 6519940c).
- docs/specs/ayumi-rsi-v1-stage-b-draft.md §9 (fold queue + A1 priority), §10.1
  (fresh holdout windows + baseline re-run rule), §7 (authority boundaries).
- docs/specs/ayumi-rsi-cabal-bar-ratified-2026-11-10.md — ratified merge bar.
- Rulings: Owner 2026-11-11 (A1 first priority); Owner 2026-11-13 (tournament
  deferred — this spec assumes no tournament availability).
