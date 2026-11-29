# Stage-B Cycle 2 — Spec A5: Shock-Persistence (FTMO Valve Variant)

- **Status:** DRAFT — pending Rin review. No commit without rin/approved (card 3329749a constraint). Merge is additionally deferred behind the sprint 2026-11-13-data-engine-recovery merge hold.
- **Spec ID:** stage-b-cycle2-a5-shock-persistence | Drafted 2026-11-13 by Satsuki (research lane) per dispatch manifest.
- **Provenance:** TJ Stocks fold item A5 (docs/specs/tj-stocks-hypothesis-fold-2026-11-11.md, commit 6519940c). **Owner ruling 2026-11-11** (commit 2e55340a): FTMO/futures adopts **option 2** — hold through adverse-news days on intact structure, but a hard daily-drawdown valve exits regardless of structure. Portfolio lane adopts option 1 (pure structural hold, no valve) and is PARKED — explicitly out of scope for this spec; prop-firm limits do not apply there. All TJ-fold rulings resolved (stage-b draft §9).

## 1. Objective

Define, operationally and testably: (a) **"intact structure"** — the precise
condition under which adverse-news ("shock") days do NOT force exits; (b) the
**hard daily-drawdown valve** — the precise trigger that exits regardless of
structure; and (c) the paired backtest that decides whether hold-on-structure
beats exit-on-shock under the ratified Cabal bar on §10.1 windows. This is a
behavior rule for live ops with a backtestable form ("hold through gap-revert
days"), not a new entry signal.

## 2. Definitions

- **Day boundary:** the FTMO account day boundary (midnight CE(S)T; config key
  `day_boundary`, stated with its UTC offset per season in the evidence pack).
- **Daily loss limit (D):** the FTMO daily-drawdown amount (5% of initial balance
  under the FTMO daily-loss rule; exact amount and source are config).
- **Day-start equity (E0):** account equity recorded at the day boundary.
- **Marked equity (EQ):** balance + unrealized P&L marked at current bid/ask.
- **Best favorable price (BFP):** the most favorable price reached since entry
  (highest high since entry for longs; lowest low for shorts), from closed H1 bars.
- **Shock event (long; mirror for shorts):** either (i) adverse excursion from BFP
  ≥ S × ATR(14, H1) with S = 1.5 (declared default, IS knob), or (ii) adverse gap
  at a day open ≥ g × ATR(14, H1) with g = 0.5 (declared default, IS knob). A
  **shock day** is a day containing ≥ 1 shock event on an open position.
- **Pivot low (H1, fractal k = 2):** bar whose low is strictly lower than the lows
  of the two bars on each side; a pivot is **confirmed** only k = 2 bars after it
  forms (no repainting; only confirmed pivots may be referenced).

## 3. Mechanism

### 3.1 "Intact structure" — operational definition

For a long position, structure is INTACT iff ALL hold, evaluated on confirmed H1
bars only:

1. The most recent two **confirmed** pivot lows L1 (older) < L2 (newer) — strictly
   ascending (higher lows intact, per fold source).
2. Current close > L2 (price holds above the last confirmed higher low).

Mirror for shorts (descending confirmed pivot highs; close below the last one).
If either condition fails, structure is BROKEN and normal exit rules apply
immediately (no shock-day protection).

### 3.2 Shock-day behavior

On a shock day with structure INTACT: hold the position — no discretionary or
news-based exit; existing mechanical exits (stops) remain live at all times. On a
shock day with structure BROKEN: normal exit rules apply (the structure break
itself is the exit condition; the shock day adds no extra exit).

### 3.3 The valve — precise trigger

- **Valve level:** V = E0 − D.
- **Trigger:** EQ ≤ V at any moment → immediately market-close ALL open positions
  (day) and disable new entries until the next day boundary. **No structure check
  is consulted** — the valve outranks everything (ruling: "exits regardless of
  structure").
- **Trigger evaluation:** intrabar touch counts (EQ computed on every tick in
  live; on every H1 bar using that bar's worst-case mark in backtest —
  conservative). Backtest fill assumption: at V or one tick worse, whichever is
  worse for the account (no favorable-fill credit).
- **Advisory line (observability only, non-binding):** a log event when
  EQ ≤ E0 − 0.8 × D. It triggers nothing.
- **Re-entry:** prohibited for the remainder of the valve day.

### 3.4 Precedence

Valve (§3.3) > structure break (§3.1) > shock-day hold (§3.2) > normal exits.

## 4. Backtest validation plan

- **Arms:** variant H (hold-on-intact-structure + valve) vs variant X (exit on
  first shock-day detection, same entries, sizing, stops, valve). Paired:
  identical signals, cost model, bar grid; the only difference is shock-day
  behavior.
- **Windows (§10.1):** IS = 2024-09-06..2026-03-31 for S, g, and pivot-k knob
  selection (frozen pre-OOS, hash-recorded); OOS = current fresh holdout
  2026-10-28..last complete bar. Retired window 2026-04-01..2026-10-27 MUST NOT be
  used. Baseline (X) re-run on the new holdout required.
- **Metrics:** OOS dExp (R), dPF, trade counts, MDD both arms; valve-fire count;
  max observed daily drawdown as % of D; shock-day hold rate; hold-vs-break
  outcome split.
- **Invariant checks (targeted, HR5 — no full suite):** assertion pass over the
  OOS event log verifying (i) valve invariant §5/AC2, (ii) no discretionary exits
  on intact-structure shock days in H, (iii) detector determinism replay.
- **Tournament deferral (Owner, 2026-11-13):** DEFERRED. Validation is
  harness-only with a full evidence pack; a tournament scorecard run, when
  restored, becomes an additional pre-merge gate. Point-in-time data requirement
  stands.
- **Live gate:** application to live/FTMO ops is Owner-gated (stage-b draft §7);
  this spec authorizes backtest evidence and a runbook draft only.

## 5. Acceptance criteria

Each with its verification method.

1. **AC1 — Detectors are deterministic and point-in-time.** Structure, shock, and
   valve computations use only closed/confirmed data (pivots confirmed k bars
   later; marks from available prices). *Verify:* targeted replay check on a 2-week
   sample (identical decisions from truncated history) + reviewer code-read.
2. **AC2 — Valve invariant.** In backtest, marked equity never falls below
   V − one tick of the instrument without a valve exit recorded, and every valve
   trigger results in full same-day flattening + entry ban until the next
   boundary. *Verify:* assertion pass over the OOS equity trace and event log,
   included in the evidence pack.
3. **AC3 — Expectancy bar.** OOS dExp ≥ +0.10 R for H vs same-window re-run X
   (ratified bar item 1). *Verify:* metric vector in the evidence pack.
4. **AC4 — PF does not regress.** OOS dPF ≥ 0 for H vs X (bar item 3). *Verify:*
   comparison table in the pack.
5. **AC5 — Trade-count floor.** ≥ 30 OOS trades in H (bar item 2). *Verify:*
   trade counts in the pack.
6. **AC6 — Hold rule honored.** Zero discretionary/news exits on intact-structure
   shock days in arm H; every structure-broken position exits under normal rules.
   *Verify:* event-log assertion counters (all zero / all conforming).
7. **AC7 — Daily-risk sanity.** Max observed daily drawdown in H ≤ D + conservative
   fill allowance, and valve-fire rate reported. *Verify:* daily-drawdown table
   (% of D) in the pack.
8. **AC8 — Declared parameters + full pack.** S, g, k, day boundary, D amount
   declared pre-OOS with recorded hash; pack carries windows, bar counts, metric
   vector, reproduction command (bar item 4). *Verify:* hash recomputation +
   pack schema check.

## 6. Rejection conditions

- **R1:** valve breach without an exit recorded (equity below V beyond the fill
  allowance) → reject (valve logic defect).
- **R2:** valve consults structure or delays exit past trigger → reject (violates
  the ruling's precedence).
- **R3:** any discretionary exit fired on an intact-structure shock day in arm H →
  reject (behavior rule not implemented).
- **R4:** structure detector uses unconfirmed/repainting pivots → reject.
- **R5:** OOS dExp < +0.10 R or dPF < 0 vs X → reject.
- **R6:** fewer than 30 OOS trades → reject as insufficient evidence.
- **R7:** any knob (S, g, k) traceable to holdout statistics → reject and flag
  under REQ-2.3.
- **R8:** X baseline not re-run on the new holdout → evidence pack invalid →
  reject.
- **R9:** portfolio-lane option 1 content appears in this spec's scope → reject
  the draft (scope violation; portfolio lane is parked by ruling).

## 7. References

- docs/specs/tj-stocks-hypothesis-fold-2026-11-11.md — item A5 row + ruling note
  (commits 6519940c, 2e55340a).
- docs/specs/ayumi-rsi-v1-stage-b-draft.md §9 (A5 option-2 ruling recorded; all
  fold rulings resolved), §10.1 (windows + baseline re-run rule), §7 (authority
  boundaries).
- docs/specs/ayumi-rsi-cabal-bar-ratified-2026-11-10.md — ratified merge bar.
- Rulings: Owner 2026-11-11 (option 2 for FTMO/futures; option 1 parked for the
  portfolio lane); Owner 2026-11-13 (tournament deferred — no tournament
  availability assumed).
