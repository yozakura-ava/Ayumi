# Stage-B Cycle 2 — Spec A1: Regime Gate Overlay on the Existing Strategy Pool

- **Status:** DRAFT (rev 2) — revised 2026-12-01 per Rin review `ayumi-a1-regime-gate-spec-review-2026-11-30.md` (CHANGES_REQUIRED, F1–F6). No commit without rin/approved (card 3329749a constraint). Merge is additionally deferred behind the sprint 2026-11-13-data-engine-recovery merge hold.
- **Spec ID:** stage-b-cycle2-a1-regime-gate | Drafted 2026-11-13 by Satsuki (research lane) per dispatch manifest; priority 1 of the cycle-2 TJ-fold specs. Revised 2026-12-01 by Satsuki (research lane).
- **Provenance:** TJ Stocks fold item A1 (docs/specs/tj-stocks-hypothesis-fold-2026-11-11.md, commit 6519940c); queued as next-cycle priority in ayumi-rsi-v1-stage-b-draft.md §9. Owner ruled A1 the first candidate ("cheapest to test, largest expected PF impact on existing strategies").

## 0. REVISION HISTORY (2026-12-01)

- **F1 [HIGH] formula ambiguity** → §2.1 (ATR variant), §2.2 (realized-vol percentile), §2.3 (warm-up + missing-bar/gap handling), §2.4 (parameter manifest additions).
- **F2 [HIGH] runner↔live H1 provenance & alignment** → §2.5 (H1 source = resample-from-M15, shared code path), §2.6 (M15-entry evaluation alignment).
- **F3 [MEDIUM] SP estimate / decomposition / live wiring** → §1.1 (SP estimate, decomposed sub-cards, explicit out-of-scope).
- **F4 [MEDIUM] pool aggregate definition** → §2.7 (instrument-pool enumeration), referenced by §3/§4/§5.
- **F5 [LOW] OOS endpoint pinning** → §3 (run-start endpoint record).
- **F6 [LOW] R5 retune manifest re-entry** → §5 (R5 amendment).

Deferred-to-Craig items from the review (VIX-feed availability, 30% gate-open floor ratification, live shadow-verify sequencing) are unchanged and remain owner decisions; they are restated in §7.

## 1. Objective

Define a **regime gate** that overlays the existing merged strategy pool and blocks
new entries outside favorable regimes, and define the **gate-on/off backtest
comparison protocol** (profit factor and max drawdown as the headline metrics) that
decides whether the gate earns a proposal under the ratified Cabal bar. The gate is
an entry filter only: it must not alter exits, sizing, or management of open
positions.

### 1.1 Scope, SP estimate, and decomposition (F3)

- **SP estimate: 4 SP** (gate overlay component ~1.5, H1 series build on the runner path ~1, gate-on/off protocol harness ~1, evidence pack + AC1 replay check ~0.5).
- **HR41 decomposition:** at ≥3 SP this card is decomposed into three sub-cards built and reviewed under the same spec: (i) H1 series build + gate component; (ii) gate-on/off protocol harness; (iii) evidence pack + AC1 truncated-history replay check. Sub-cards carry no separate acceptance criteria; AC1–AC7 are verified on the assembled card.
- **LIVE WIRING IS OUT OF SCOPE FOR THIS CARD.** No live-roster, RegimeDetector-live, or live `regime_label` recording changes are made here; live-side H1/RegimeDetector wiring belongs to the record-everything Part B / a sibling card (memo: ayumi-confidence-regime-recording-decision-memo-2026-11-30.md, priced +0.5–1 SP there). §2.5's shared-code-path requirement is a design constraint this spec imposes so the future live wiring is parity-structural, not work done in this card.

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
   percentile must not be extreme, per §2.2 (percentile ≤ 80, declared default,
   IS knob). If a point-in-time VIX index feed exists in the market-data store,
   direct VIX with a declared ceiling is the preferred proxy; the feed used must
   be named in the evidence pack. (Feed availability is a deferred-to-Craig data
   decision, review §Deferred items 1; until ruled, the realized-vol default is
   the only tested proxy for this cycle.)

### 2.1 ATR variant — pinned (F1.1)

ATR is **Wilder-smoothed ATR(14)** on H1 closed bars: True Range
TR(t) = max(H(t)−L(t), |H(t)−C(t−1)|, |L(t)−C(t−1)|); ATR(14)(t) = prior ATR +
(1/14)·(TR(t) − prior ATR), i.e. Wilder RMA with α = 1/14, seeded at bar 14 with
the simple mean of TR(1..14). The expansion component's SMA(ATR(14), 100) is a
simple arithmetic mean of the last 100 Wilder-ATR(14) values on closed bars. **Not**
SMA-of-TR. Comparison is strict `>` on the last fully closed H1 bar.

### 2.2 Realized-vol percentile — pinned (F1.2)

- **Statistic:** close-to-close **sample standard deviation (ddof=1)** of the last
  **504 H1-bar log returns** (21 calendar days × 24 H1 bars/day for the 24h
  XAUUSD instrument), computed on closed bars only.
- **Annualization:** multiply by **√(24·252) = √6048** (bars-per-day × trading
  days per year for a 24h instrument). No per-instrument day-count adjustment
  exists in this cycle (pool is XAUUSD-only, §2.7).
- **Percentile:** the current value is ranked against the trailing **252 calendar
  days = 6048 H1 bars** distribution of the same daily-recomputed statistic (one
  value per H1 bar, using that bar's trailing 504-return window). Percentile =
  (count of trailing-window values **strictly less than** current) / (count of
  valid trailing values) × 100, rank-based, **no interpolation**.
- **Ceiling:** gate requires percentile **≤ 80 inclusive** (values exactly 80.0
  pass). This is a declared default and an IS knob.
- The distribution excludes the current bar (no self-inclusion); values with an
  incomplete trailing window are excluded, governed by §2.3 warm-up.

### 2.3 Warm-up and missing-bar/gap handling — pinned (F1.3, F1.4)

- **Warm-up minimum:** the gate may emit OPEN/CLOSED only when the instrument has
  **≥ 6,048 closed H1 bars** (252 calendar days) of history **and** all component
  series are fully formed (SMA(200) needs 200 closed bars; Wilder-ATR(14) + its
  SMA(100) need 114; the vol percentile needs 6,048 + 504). The binding minimum is
  therefore **6,552 closed H1 bars** at decision time.
- **Gate state during warm-up: `warmup_no_call`.** Entries are permitted (no
  dead zone) and each such entry is tagged `gate=warmup_no_call` in trade
  records. Warm-up entries are **excluded** from AC5 gated trade counts, AC6
  gate-open fractions, and qualifying-family dPF/dExp — they are reported
  separately in the evidence pack. Warm-up history precedes the IS window
  (2024-09-06), so warm-up states must be exhausted using pre-IS history; no
  `warmup_no_call` entry may occur inside IS or OOS.
- **Missing-bar/gap handling:** the H1 series is built only from §2.5 resampled
  buckets containing **exactly four closed M15 bars**; a bucket with any missing
  M15 parent (weekend/session gap, missing data) is **discarded — no
  interpolation, no partial buckets**. All component series are computed on the
  accepted closed-bar sequence only. Staleness: if the last closed H1 bar closed
  more than **2 hours** before decision time (stale feed), the gate emits
  `stale_no_call` and **blocks** the entry (conservative default, hash-declared).
  Components never "warn and fire" on stale or gapped inputs.

### 2.4 Parameter manifest additions (F1)

In addition to §2's thresholds, the hash-recorded pre-OOS parameter manifest
declares: ATR variant (Wilder, α=1/14, seed rule §2.1); vol statistic and
window (504 returns / 21 calendar days), annualization factor √6048, percentile
definition (rank-based, strict-less-than, ≤80 inclusive, 6048-bar distribution);
warm-up minimum 6,552 closed H1 bars; warm-up state semantics
(`warmup_no_call`, permitted, excluded from AC5/AC6/dPF/dExp); stale threshold
2h with block; resample rule (§2.5); evaluation alignment (§2.6); pool
enumeration (§2.7); OOS-endpoint record (§3).

### 2.5 H1 source — pinned: resample from M15, shared code path (F2)

**H1 bars do not come from a native H1 feed.** They are resampled from the M15
series by **one shared module** used verbatim by both the cycle runner and (when
Part B wires it) the live roster, so runner↔live parity is structural: same
resample function, same inputs, same bucket rule. Resample rule, pinned:

- Buckets are UTC hour windows **[HH:00, HH+1:00)**; a bucket closes when its
  **HH:45 M15 bar closes**.
- Bucket OHLC = first-open / max-high / min-low / last-close over its four M15
  bars; bucket volume = sum. Buckets with ≠ 4 M15 bars are discarded (§2.3).
- Backtest reads the identical snapshot-derived M15 series the cycle runner
  already uses; no additional feed, subscription, or data purchase is required
  (cost of the native-feed alternative avoided: extra aggregation series would
  otherwise be an M15-vs-H1 divergence risk, which this rule eliminates).

### 2.6 H1/M15 evaluation alignment — pinned (F2)

For M15-entry strategies, an entry at time t evaluates the gate against the
**H1 bucket that closed at or before t** — i.e. an entry at **HH:15 uses the
bucket that closed at HH:00** (the [HH−1:00, HH:00) bucket), never the forming
[HH:00, HH+1:00) bucket. This holds identically in both arms (gate-on and
gate-off) and in any future live evaluation. No off-by-one interpretation is
left to the builder; AC1's truncated-history replay must reproduce this
alignment exactly.

### 2.7 Instrument pool — pinned enumeration (F4)

"Pool aggregate" means: **instrument = XAUUSD, timeframe M15, exactly the four
cycle families — `kz-adx`, `dc-rsi`, `sq-vol`, `lbo` — as enumerated in the
runner's `FAMILIES` spec and present in `data/rsi/cycle-003-review.json` /
`cycle-004-review.json`.** No other instrument, symbol family, or timeframe is
in scope for this cycle. AC2/AC3/R2/R3/R4 pool-aggregate figures are computed
over exactly these 4 families on XAUUSD; per-family figures are per the same
enumeration. This enumeration is part of the §2.4 parameter manifest.

**Evaluation timeframe:** gate components compute on H1 for all pool strategies
(fold source: "gate on/off PF comparison, M15+H1"); M15-entry strategies are
evaluated with the same H1 gate per §2.6. A gate-computed-on-entry-timeframe
variant is a permitted IS knob cell only.

**Overlay semantics:** gate CLOSED blocks new entries only. Open positions keep
their existing exits and management untouched. Gate-state changes never force
flattening. Flattening-on-gate-close is out of scope for this cycle.

**Parameters:** every threshold (SMA length 200, ATR 14/100, vol window 21/252,
percentile ceiling 80, any VIX feed ceiling) plus every §2.4 pinned choice is
declared before any OOS run and hash-recorded in the evidence pack (ratified bar
REQ-2.3: no post-hoc thresholds). Knob exploration happens on IS only (§10.1
windows).

## 3. Gate-on/off backtest comparison protocol

- **Windows (ayumi-rsi-v1-stage-b-draft.md §10.1):** IS = 2024-09-06..2026-03-31;
  OOS = the current fresh holdout 2026-10-28..last complete bar. The retired
  2026-04-01..2026-10-27 window MUST NOT be used as evidence. Purge/embargo ≥ 1
  week per §10.1.
- **OOS endpoint pinned at run start (F5):** before any threshold comparison,
  the evidence pack records the run date (UTC), the **data snapshot id and its
  sha256**, and the **timestamp of the last complete H1 bar** (equivalently the
  last complete M15 bar) that defines the OOS endpoint for that run — the same
  snapshot-pinning discipline demonstrated in the 2026-11-30 cycle run. A run
  whose pack lacks this record is invalid (R7 scope).
- **Baselines:** every included pool strategy (§2.7) is re-run gate-OFF and
  gate-ON on the **new** holdout; comparisons against numbers produced on any
  other window are invalid (§10.1 baseline re-run rule).
- **Paired comparison:** identical entries, sizing, exits, cost model, and bar grid
  in both arms; the only difference is the gate.
- **Metrics:** per strategy family and pool-aggregate (§2.7) — OOS profit factor
  (dPF = gate-on PF − gate-off PF), OOS max drawdown on the closed-trade equity
  curve at the shared bar grid (gate-on MDD vs gate-off MDD), OOS delta
  expectancy in R (dExp), OOS trade counts, gate-open bar fraction on IS and OOS.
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
   closed at decision time; no lookahead in any component, including §2.6
   alignment. *Verify:* targeted shifted-bar replay check on a 2-week sample
   window per included instrument (gate decisions must be identical when
   recomputed from truncated history, including the HH:15-uses-HH:00-bucket
   rule) plus reviewer code-read; assertion script referenced in the evidence
   pack.
2. **AC2 — PF does not regress OOS.** dPF ≥ 0 for the pool aggregate and for
   every qualifying family (pool = §2.7). *Verify:* comparison table (gate-on vs
   re-run gate-off baseline, new holdout) in the evidence pack.
3. **AC3 — Drawdown does not worsen OOS.** Gate-on OOS MDD ≤ gate-off OOS MDD
   for the pool aggregate (§2.7). *Verify:* MDD figures from the same
   equity-curve extraction in both arms, stated with the bar grid used.
4. **AC4 — Expectancy bar.** OOS dExp ≥ +0.10 R for every qualifying family
   (ratified bar item 1). *Verify:* dExp in the evidence pack metric vector, vs
   the same-window re-run baseline.
5. **AC5 — Trade-count floor.** ≥ 30 gated OOS trades for at least one qualifying
   family, and pool-aggregate gated OOS trades ≥ 30 (§2.7 enumeration;
   `warmup_no_call` entries excluded per §2.3). *Verify:* trade counts per family
   and aggregate in the evidence pack.
6. **AC6 — Non-degenerate gate.** Gate-open bar fraction ≥ 30% on IS. *Verify:*
   open-fraction statistic per instrument in the evidence pack.
7. **AC7 — Declared parameters.** All gate parameters (§2.4 manifest) declared
   pre-OOS with a recorded hash; pack contents match the hash; the §3 run-start
   endpoint record is present. *Verify:* parameter manifest hash in the pack
   recomputed by the reviewer.

## 5. Rejection conditions

- **R1:** any gate input is not point-in-time (e.g., VIX or realized-vol series
  misaligned with instrument bars, partial-bar reads, §2.6 misalignment) →
  reject.
- **R2:** pool-aggregate (§2.7) OOS dPF < 0 → reject.
- **R3:** pool-aggregate (§2.7) OOS MDD worsens vs gate-off → reject (drawdown
  reduction is the gate's purpose).
- **R4:** no family and not even the pool aggregate reach 30 gated OOS trades →
  reject as insufficient evidence.
- **R5:** gate-open fraction < 30% on IS → one IS-only retune permitted; a second
  failure → reject for this cycle. **The retuned parameters must be re-declared
  and re-hashed in the §2.4 parameter manifest BEFORE any OOS run on the retuned
  configuration** (F6); an OOS run executed before the retune re-hash is invalid
  under R6/R7 discipline.
- **R6:** any threshold traceable to holdout statistics → reject and flag under
  REQ-2.3 (no post-hoc thresholds).
- **R7:** baseline numbers compared across different windows (violating §10.1),
  or a run lacking the §3 run-start endpoint record → reject the evidence pack
  as invalid.

## 6. References

- docs/specs/tj-stocks-hypothesis-fold-2026-11-11.md — item A1 row (commit 6519940c).
- docs/specs/ayumi-rsi-v1-stage-b-draft.md §9 (fold queue + A1 priority), §10.1
  (fresh holdout windows + baseline re-run rule), §7 (authority boundaries).
- docs/specs/ayumi-rsi-cabal-bar-ratified-2026-11-10.md — ratified merge bar.
- docs/research/ayumi-part-studies-cycle-run-2026-11-30.md — snapshot discipline,
  RegimeDetector null-label finding, FAMILIES enumeration.
- docs/research/ayumi-confidence-regime-recording-decision-memo-2026-11-30.md —
  live-wiring scope (+0.5–1 SP, Part B) and shadow-verify sequencing.
- data/build-rin-reviews/ayumi-a1-regime-gate-spec-review-2026-11-30.md — rev-2
  trigger (CHANGES_REQUIRED, F1–F6).
- Rulings: Owner 2026-11-11 (A1 first priority); Owner 2026-11-13 (tournament
  deferred — this spec assumes no tournament availability).

## 7. Deferred-to-Craig items (unchanged from review)

1. VIX proxy vs realized-vol default — data-owner decision on feed availability;
   until ruled, §2.2 realized-vol is the only tested proxy for this cycle.
2. Gate-open floor 30% (AC6/R5) — policy number; owner ratification of it as the
   non-degeneracy bar.
3. Live shadow-verification sequencing — Part B / sibling-card scheduling, not
   resolvable in this spec (§1.1).
