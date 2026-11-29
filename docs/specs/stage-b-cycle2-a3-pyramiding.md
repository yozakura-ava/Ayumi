# Stage-B Cycle 2 — Spec A3: Pyramiding (Add-to-Winners) as Testable Constraints

- **Status:** DRAFT — pending Rin review. No commit without rin/approved (card 3329749a constraint). Merge is additionally deferred behind the sprint 2026-11-13-data-engine-recovery merge hold.
- **Spec ID:** stage-b-cycle2-a3-pyramiding | Drafted 2026-11-13 by Satsuki (research lane) per dispatch manifest.
- **Provenance:** TJ Stocks fold item A3 (docs/specs/tj-stocks-hypothesis-fold-2026-11-11.md, commit 6519940c). **Owner ruling 2026-11-11, approved option 1** (commit 8d4f253b): add-to-winners only; adds capped ≤ 2× base size; each add carries its own stop such that a full stack reversal stays within ~50% of the FTMO daily loss limit; cut at initial-stop breach; never add to losers. Cleared for spec in the next cycle (stage-b draft §9).

## 1. Objective

Encode the approved pyramiding rule as **individually testable constraints** on top
of an existing strategy's exit model, and validate the variant against a
**flat-size baseline** (identical entries, exits, and base size, no adds) under the
ratified Cabal bar on §10.1 windows. Pyramiding is an exit-management/position-
management overlay; it does not change entry logic.

## 2. Definitions

- **Base size (s0):** the strategy's normal position size for the trade.
- **Base risk (R):** loss at the base position's initial stop, in account currency.
- **Stack:** the set of fills belonging to one trade (base + adds), with per-fill
  stops. Stack size s = base + cumulative added size.
- **Floating P&L (R units):** stack unrealized P&L divided by R.
- **Daily loss limit (D):** the FTMO daily-drawdown limit amount for the account
  (5% of initial balance under the FTMO daily-loss rule; exact amount and its
  source are config, named in the evidence pack).
- **Worst-case stack loss (WCS):** loss if every stop in the stack fills at its
  stop price from the current stack, i.e. Σ over fills of (fill price − stop
  price) × fill size, sign-adjusted per direction, at the moment of evaluation.

## 3. Mechanism — testable constraints

The variant is valid only if ALL of C1–C7 hold at every decision point and every
event in the backtest log. Each constraint is separately assertable.

- **C1 — Add-to-winners only.** An add may fire only while the stack's floating
  P&L ≥ +1.0 R (declared default trigger; the threshold is an IS knob, frozen
  before OOS). Add decisions evaluated on closed bars of the strategy timeframe.
- **C2 — Add cap ≤ 2× base.** Cumulative added size ≤ 2 × s0 at all times (max
  stack = 3 × s0). Default add step = 1 × s0 (IS knob: step size, max add count —
  steps and count must jointly respect the 2× cap).
- **C3 — Per-add stops.** Every add is protected by its own stop order from the
  moment of its fill, placed at add-entry − per-add stop distance (longs; mirrored
  for shorts). A stack containing any unprotected fill is a violation.
- **C4 — Stack safety bound.** Before any add executes, the projected WCS with the
  add included must be ≤ 50% × D (ruling: "a full stack reversal stays within ~50%
  of the FTMO daily loss limit"). If the contemplated add would breach the bound,
  the add is skipped (default; a size-reduced add is a permitted IS knob). This
  check is a hard precondition, not advisory.
- **C5 — Never add to losers / no adds after any stop breach.** If any stop in the
  stack has been hit during the trade's lifetime, or stack floating P&L ≤ 0 at an
  add-decision time, no add may fire.
- **C6 — Initial-stop breach flattens the stack.** The base position's initial
  stop closes the ENTIRE stack (base + all adds) — no partial exits.
- **C7 — Monotone tightening.** Stack stops may only move in the favorable
  direction (tighten); widening any stop is a violation.

**Interaction with A5 (shock-persistence valve, separate spec):** C4 caps
stack-driven worst-case loss at 50% of D so a stack reversal alone cannot trip the
A5 daily-DD valve; the two specs are independently testable and their combination
is validated in the A5 spec's plan, not here.

## 4. Backtest validation plan

- **Arms:** variant P (pyramiding overlay, C1–C7) vs flat-size baseline (same
  entries, exits, s0; no adds). Paired: identical signals, cost model, bar grid.
- **Windows (§10.1):** IS = 2024-09-06..2026-03-31 for trigger/step/stop-distance
  knob selection (frozen pre-OOS, hash-recorded). OOS = current fresh holdout
  2026-10-28..last complete bar. Retired window 2026-04-01..2026-10-27 MUST NOT be
  used. Baseline re-run on the new holdout is required for comparison.
- **Metrics:** OOS dExp (R), dPF, trade counts (bar item 2 floor), MDD both arms,
  add frequency, WCS distribution across open-stack snapshots (report P50/P99/max
  as % of D), valve-proximity statistic (max stack-driven daily drawdown as % of
  D).
- **Constraint verification:** an assertion pass over the full backtest event log
  checking C1–C7 independently (one targeted check per constraint; HR5 — no full
  suite).
- **Tournament deferral (Owner, 2026-11-13):** DEFERRED. Validation is harness-only
  with an evidence pack (ratified bar item 4); a tournament scorecard run, when
  restored, becomes an additional pre-merge gate. Point-in-time data requirement
  stands for all inputs.
- **Live gate:** FTMO/production use remains Owner-gated (stage-b draft §7); this
  spec authorizes backtest evidence only.

## 5. Acceptance criteria

Each with its verification method; HR5 targeted checks only.

1. **AC1 — Constraint conformance.** Zero violations of C1–C7 across the OOS event
   log. *Verify:* assertion pass results (per-constraint counters, all zero)
   included in the evidence pack; reviewer may re-run any single constraint check.
2. **AC2 — Expectancy bar.** OOS dExp ≥ +0.10 R vs the same-window re-run
   flat-size baseline (ratified bar item 1). *Verify:* metric vector in the pack.
3. **AC3 — Trade-count floor.** ≥ 30 OOS trades in the variant arm (bar item 2;
   adds raise exposure without adding independent trades — the floor applies to
   trade count, not fill count). *Verify:* trade vs fill counts in the pack.
4. **AC4 — PF does not regress.** OOS dPF ≥ 0 vs baseline (bar item 3). *Verify:*
   comparison table in the pack.
5. **AC5 — Safety bound honored in practice.** Max observed WCS across all
   open-stack snapshots ≤ 50% × D in both arms. *Verify:* WCS distribution table
   (% of D) in the pack, recomputable from the event log.
6. **AC6 — Declared parameters.** Add trigger, step size, add count, per-add stop
   distance, and D amount declared pre-OOS with recorded hash; pack matches.
   *Verify:* hash recomputation by the reviewer.
7. **AC7 — Full evidence pack.** Parameter diff vs baseline (overlay params only),
   windows + bar counts, full metric vector, reproduction command (bar item 4).
   *Verify:* pack schema check.

## 6. Rejection conditions

- **R1:** any C1–C7 violation observed anywhere in the OOS log → reject.
- **R2:** OOS dExp < +0.10 R vs baseline → reject.
- **R3:** OOS dPF < 0 vs baseline → reject.
- **R4:** any snapshot with WCS > 50% × D → reject (safety bound breached in
  practice, even if C4 checks passed at add time — indicates gap/fill modeling
  error).
- **R5:** fewer than 30 OOS trades → reject as insufficient evidence.
- **R6:** any add parameter traceable to holdout statistics → reject and flag
  under REQ-2.3.
- **R7:** baseline not re-run on the new holdout (comparison across windows) →
  evidence pack invalid → reject.

## 7. References

- docs/specs/tj-stocks-hypothesis-fold-2026-11-11.md — item A3 row + approved
  option 1 (commits 6519940c, 8d4f253b).
- docs/specs/ayumi-rsi-v1-stage-b-draft.md §9 (A3 ruling recorded; spec cleared),
  §10.1 (windows + baseline re-run rule), §7 (authority boundaries).
- docs/specs/ayumi-rsi-cabal-bar-ratified-2026-11-10.md — ratified merge bar.
- Rulings: Owner 2026-11-11 (option 1 approved); Owner 2026-11-13 (tournament
  deferred — no tournament availability assumed).
