# Ayumi RSI v1 — STAGE B Spec (REVISED DRAFT, post-challenge)

- **Status:** APPROVED by Owner, 2026-11-10 ~02:51Z (verbatim in-session 'approve'). All 14 Kaito-challenge findings (docs/specs/ayumi-rsi-v1-stage-b-challenge-kaito.md) adopted in rev 2. Build authorized: Stage B preconditions first (card 1a08aed2); cycles run under these rules.
- **Spec ID:** ayumi-rsi-v1-stage-b-draft (rev 2) | Drafted 2026-11-10 by Ava; challenged by Satsuki (Kaito role); revised same day.
- **Standing inputs:** ratified merge bar (ayumi-rsi-cabal-bar-ratified-2026-11-10.md); golden spec B-REQ-1..N; Owner rulings 2026-11-10 (runner image; exit gate 4 merges, time component removed; R:R floor 1.5 start).

## 1. Calibration basis (cycle-001 observed evidence)

Unchanged from rev 1: F1 resolved by bar ratification; F2 inert parameters; F3 tournament-CLI environment gap (resolved: authorised runner image, Owner 2026-11-10); weak strategy pool motivates S5.

## 2. S1 — Exit gate redesign (B-REQ-1, Rei) — rev 2: anti-farm + declared protocol + ratchet

Autonomy level (c) is earned when ALL hold:
1. **Four qualifying merges** (was: 4 merges; now anti-farm per K1):
   - each merge clears the ratified bar AND a **per-merge effect-size floor** (OOS dExp >= +0.10R stays the floor; a merge with dExp in the bottom quartile of the ratified bar's plausible range does not count toward the four);
   - merges count only if from **distinct strategy families** (max 2 per family);
   - a **consumed-hypothesis registry** (hash-anchored) prevents re-proposing the same hypothesis as a 'new' merge.
2. **Declared live-benchmark protocol, fixed before the gate counts anything** (K2): window = 4 weeks forward-filled trades per merge; metric = absolute net expectancy (R) AND dExp vs baseline; **absolute floor: every counted merge must be net-positive in absolute R on its live window** — beating a losing baseline does not qualify.
3. **(c)->(a) ratchet RE-ADDED** (K3/K12, golden B-REQ-4): any injected-breach failure, verifier failure, or anchor mismatch AUTO-DEMOTES the loop to (a) proposals-only, effective immediately; Owner is informed, not asked. Re-escalation requires a fresh passing evaluation.
4. **Recorded weakening (K13, deliberate):** Owner ruled 2026-11-10 that the time-in-operation component is removed — the gate is merge-count-only. This materially weakens golden REQ-3.4's durability check and is accepted as a conscious tradeoff by the owner; revisit trigger: any (c)-era incident.

## 3. S2 — Independent verification + structurally isolated anchor store (B-REQ-2, Kaito) — rev 2

- **Structural isolation, not promise** (K4): anchor store lives under a **dedicated OS user** (distinct uid from builder and loop accounts) reachable only via an **append-only endpoint**; a uid write-probe precondition runs each cycle and fails the cycle if the loop account can write; **chain head hash published externally** (out-of-repo, e.g. gateway-owned file + commit to a second remote) so forgery is detectable.
- **Verifier independence** (K5): deterministic-sampler seeds are pinned INTO the anchor payload per cycle; the verifier independently recomputes trade sets and metrics from raw bars for every block verdict plus sampled passes — it never trusts loop-computed numbers.
- **Automated head-check** (K6): every cycle start verifies the anchor chain head against the published hash; mismatch = auto-demotion per S1.3.
- **Separation of duties:** read-verify is automatable; any write-repair of the anchor store is Owner-lane only.

## 4. S3 — Breach/rollback hardening (B-REQ-3)

Unchanged from rev 1: injected-breach rollback drill required; clean-rollback-only does not count.

## 5. S4 — Harness integrity — rev 2

- **Runner image (Owner ruling):** authorised prebuilt image with tournament CLI; F3 perf fix (O(N^2) correlation scan / 5000-bar cap) is a **PRECONDITION card** — sequencing per K8: no confluence proposal can be generated until it lands, because the 0.7-correlation rule + 30-trade OOS floor are jointly infeasible under the current cap.
- **Inert-parameter guard, hardened** (K7.3): guard identity is (signals, orders, fills, exits) tuple equality — not raw byte equality — so floor/threshold changes cannot dodge it while leaving trades identical.
- Exit-model coverage map retained; acceptance criteria added in S5/S2 (independent re-derivation, K10).

## 6. S5 — Strategy-pool upgrade — rev 2: R:R floor is Owner-owned

1. **Multi-factor confluence** (>=2 independent signal sources; constituents correlated > 0.7 do not count separately). Unchanged.
2. **Expected-move model with acceptance criteria** (K9): the evidence pack carries the IS-window outcome distribution AND the verifier runs a calibration check (predicted vs realised on OOS); a miscalibrated distribution fails the proposal.
3. **R:R floor — Owner-owned config** (K7, supersedes the earlier in-loop-tunable ruling): floor starts at 1.5. The loop MAY PROPOSE floor changes per strategy family with supporting evidence; **only Owner sets them**. **Gate reading (Owner ruling (b), 2026-11-10):** the floor is evaluated against `capturable_reward_rr` - the reward the simulated exit model actually books - NOT the offered/bar-extreme MFE reading (`expected_rr`, mean true MFE-R), which is reported as context only. The floor version hash is anchored with every proposal so threshold-fitting against an unannounced floor change is impossible. Rationale: an R:R floor that the optimizer controls is a gate input turned gate output — it enables exactly the threshold-fitting REQ-2.3 forbids and mechanically starves the 30-trade OOS bar.
4. **'Running' defined** (K11): a merged improvement counts toward the S1 gate only once it has produced filled forward trades in its live window.
5. **Re-anchored carried requirements** (K14): S1's baseline sources explicitly re-anchor golden REQ-1.1 (review artifact schema), REQ-2.3 (no post-hoc thresholds), REQ-4.4 (reproduction) — all remain binding.

## 7. Authority boundaries (unchanged)

Level (a) proposals-only until S1 gate passes AND Owner confirms the flip. Production/live money/FTMO: always Owner-gated. Merge-bar changes, R:R floor values, anchor-store writes: Owner-lane.

## 8. Open decisions for Owner — ALL RESOLVED 2026-11-10

1. Environment: runner image (Owner). 2. R:R floor: 1.5 start, now Owner-owned config per K7 (Owner accepted via 'I agree with your fixes'). 3. Exit gate: 4 qualifying merges, time component removed (Owner; recorded as deliberate weakening per K13).

## 9. External hypothesis queue — TJ Stocks fold (2026-11-11)

Owner-directed input: 2-year TJ Stocks Substack review folded into the loop's
candidate queue. Futures-relevant proposals (regime gate A1, volume-confirmed
breakout A2, pyramiding rule A3, exhaustion-exit overlay A4, shock-persistence A5,
holding-horizon sweep A6) are enumerated with proposed loop entries in
`docs/specs/tj-stocks-hypothesis-fold-2026-11-11.md`. Portfolio-lane items (B1–B6)
are parked and must NOT enter the futures tournament scorecard path.
Priority for next cycle: **A1 regime gate first** (cheapest test, applies as an
overlay to existing strategy pool). A3/A5 need a Owner ruling on pyramiding vs
FTMO constraints before any spec work.

**Ruling (Owner, 2026-11-11):** A3 pyramiding APPROVED under option 1 — adds
capped ≤2× base size, per-add stops sized so a full stack reversal stays within
~50% of the daily loss limit. A5 (shock-persistence) remains pending ruling.
Spec work for A3 may proceed in the next cycle alongside A1.

**Ruling (Owner, 2026-11-11):** A5 shock-persistence — FTMO/futures adopts
option 2: hold through adverse-news days on intact structure, but a hard
daily-drawdown valve exits regardless of structure. Portfolio lane adopts
option 1 (pure structural hold; no prop-firm limits). All TJ-fold rulings now
RESOLVED; A1/A3/A5 cleared for next-cycle specs.

## 10. Evaluation windows — holdout reset + walk-forward roadmap (rev 3, 2026-11-11)

Owner decision 2026-11-11 (resolving the E1/E2 gate; audit G1/G2,
data/rsi/verify-e1-*.json + verify-e2-*.json evidence):

### 10.1 Immediate: fresh holdout window

- **Retired (history-only):** OOS 2026-04-01..2026-10-27. This window is
  burnt — cycle-002..004 selection pressure plus the E1/E2 verification
  passes have consumed its out-of-sample status. It may be reported for
  historical continuity but MUST NOT be used as evaluation evidence for
  any new merge or the cycle-5 gate.
- **IS:** 2024-09-06..2026-03-31 (unchanged).
- **New OOS holdout:** 2026-10-28..last complete bar, boundary advanced
  forward at each cycle close so the holdout always ends at the last
  complete bar.
- **Purge/embargo gap:** >= 1 week between IS end and holdout start
  (builder documents the concrete choice per cycle; the 2026-03-31 IS
  end vs 2026-10-28 holdout start satisfies this with ~7 months of
  embargo, comfortably covering leakage risk).
- **Cycle-5 gate language:** knob cells run on the NEW holdout only;
  comparisons against cycle-004 baselines require baseline RE-RUNS on
  the new window (fixes audit debt 3 / E3-adjacent confound — results
  on different windows are not comparable).
- **floor_version_hash unchanged:** b237c56e... (the R:R floor is
  window-independent). The window anchor (start/end dates + bar counts)
  is recorded per cycle in the review JSON instead.

### 10.2 Long-term roadmap: walk-forward rolling evaluation

Target design, migration gated on the central market-data store being
live and backfilled (so rolling windows never lack bars):

- Rolling train window: ~18 months. Rolling forward-test window:
  ~3 months. Stepped forward each cycle (walk-forward).
- At each step: re-fit/calibrate on train, evaluate on the fresh forward
  window, then roll. No window is reused for evaluation after it has
  informed selection.
- Migration is a separate build card; until it lands, section 10.1
  governs all evaluation.
