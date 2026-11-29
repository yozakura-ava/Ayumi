# Ayumi RSI Cycle v2 — Golden Spec

```yaml
spec_version: 1.1.0
supersedes: docs/specs/ayumi-rsi-cycle-v2-1.0.0.md
consumed_by: []
project: rsi-cycle-v2
origin_tree: data/sprint-plans/2026-11-23-rsi-cycle-v2-grilling.json   # workspace repo
discovery: data/sprint-plans/2026-11-23-rsi-cycle-v2-genesis-discovery.json
council_round_1: data/council/reviews/rsi-cycle-v2-kaito-2026-11-23-r1.md   # workspace repo
status: APPROVED v1.1.0 — owner approval recorded 2026-11-23T17:17Z (docs/specs/rsi-cycle-v2-approvals.md, incl. RSI2-10); frontmatter corrected 2026-11-24 (council wave3-gate finding, Rei/Sora)
```

**Origin anchors.** Owner 2026-11-23 15:45Z (analyze failures for collaborative evidence; more strategy styles; confluence markers to weed out bad trades; failure→winning; meta-analyze our process; counter the LLM-average failure mode; measurable progression). Owner 15:49Z (option 3 — full restructure; "critical component… do it right"). Owner 15:53Z (tier C shortly after core; roster freeze approved; full Genesis protocol ordered). Owner 16:02Z via ask_user (Q1 coverage-audited exact replay; Q2 meta-test kill-line N=3).

## Changelog

- **v1.1.0 (2026-11-23, post council round 1 — Kaito, CHALLENGE verdict 0.96):** added RSI2-14 temporal firewall + mandatory null calibration (findings: statistical control, reinforcing loop); RSI2-15 replay/artifact integrity manifest (artifact integrity); RSI2-16 TFT missingness policy (data semantics); tightened conversion AC (minimum effect, locked population, paired, all-attempts); operationalized meta-test decision statistic (denominator, matched allocation, endpoint, re-decide trigger); elevated RSI2-10 from inferred to enumerated + owner-approval-seeking; slice ownership table incl. recovery/escalation (ownership); tier C contradiction resolved (knowledge feeds only, owner gate, no market-data vendors); B4 one-lens pilot gate before six-lens fan; TFT contract versioned with B1 consumer-compatibility exit gate.
- **v1.0.0:** initial golden spec from draft + grilling tree resolutions.

## Council challenge record

| Round | Challenger | Verdict | Findings | Disposition |
|---|---|---|---|---|
| 1 | Kaito (systems) | CHALLENGE — revise before approval (0.96) | 11 (6 critical, 1 high, 2 medium rework, 2 other-critical) | ALL addressed in v1.1.0 (see Changelog); round 2 pending on the revised text if owner requests or readiness re-score flags residual disputes |

---

## 1. Objectives & success definition

**Objective.** Restructure the RSI research loop from grid-spray-and-report to analyze-first: every factory outcome — especially failures — becomes feature-tagged evidence; hypotheses are generated from mined, adversarial, style-lens, and external sources under anti-average discipline; confluence filters compose to convert failing families toward viability; and the loop demonstrably gets smarter over time — **with statistical controls that dampen false discovery, not just detect it after the fact.**

**Success definition (checkable):**
- **S1.** First retro-mining run produces a coverage-honest loser/survivor profile report over the replayable subset of the ~1,058 past cells (coverage % = replayable / enumerated, formula fixed in §3 RSI2-2), and ≥1 **calibration-passing** mined hypothesis enters pre-registered testing.
- **S2.** Within the first 3 v2 cycles, ≥1 family cell is **converted** — defined exactly in RSI2-7: OOS expectancy on the untouched evaluation partition flips negative→positive with **Δ ≥ +0.10R minimum effect**, floors intact, ≥30 OOS trades, paired same-cell comparison, eligibility population locked at cycle start, and ALL attempted conversions reported (failures included, giving the mortality denominator). Honest failure to convert is reported with diagnosis.
- **S3.** Meta-test verdict by end of cycle 3 per the pre-registered decision rule in RSI2-9.
- **S4.** Every v2 cycle auto-emits the progression scorecard with fixed-population denominators (RSI2-9).

## 2. Scope / non-goals

**In scope:** the five v2 stages, v2 runner integration, retroactive replay tooling, Desk wiring, tier C knowledge-feed enablement shortly after core.

**Non-goals (load-bearing):**
- No changes to the evaluation chain, cost model, factory fanout machinery, or BQES admission.
- No live/demo promotion path changes; Owner-owned floors and gates immutable from the build side.
- **No new market-data vendors.** Tier C uses knowledge feeds only (research digests), never price/data feeds; any tier C source requires Owner's explicit approval at B7 dispatch (resolves council contradiction finding).
- No parameter re-tuning inside filter composition.
- Not fixing the order-path bug (card 3eb20a89, separate urgent lane).

## 3. Functional requirements

**Statistical control block (new in v1.1.0 — council findings: reinforcing loop, undefined H1/H2, optional permutation):**

| REQ | Requirement | Origin |
|---|---|---|
| RSI2-14 | **Temporal firewall.** Every hypothesis records three partitions at intake: (a) **discovery window** — data the anomaly was mined/selected on; (b) **registration** — intake timestamp + frozen gates; (c) **evaluation windows** — untouched fresh holdouts never used in any prior mining, selection, or filter-ranking step. Greedy filter selection (RSI2-7) ranks on the discovery partition ONLY; conversion verdicts read the evaluation partition ONLY. Partition assignments are immutable per hypothesis. **Mandatory null calibration:** a mined split may enter the backlog only if its permutation null (within its mining batch, ≥1000 permutations or exact where computable) gives family-wise p < 0.05. **H1/H2 defined:** chronological halves of the discovery window; a split is H1/H2-stable only if direction agrees in both halves. **Replication gate:** no finding reaches STABLE-CONFIRMED without replication in ≥1 independent cell (different symbol or non-overlapping window). **Correlation cap:** ≤3 hypotheses per cycle may share any factor family (extends the 30% source quota). **Quarantine:** mined tuples that fail calibration are quarantined; re-registration requires recorded new evidence (reask discipline). | council r1 (critical ×2); intent 15:45Z |
| RSI2-15 | **Replay/artifact integrity.** Every replay run carries a manifest: code commit, container digest, env fingerprint, source-bar file hashes, seeds, anchors, schema version, checksums. Per-trade artifacts are written versioned-schema (`tft_trade_v1`), path-indexed by cell, with atomic completion markers (write-temp-then-rename); corruption → quarantine dir + that cell halts (never silently skipped); partial replay is resumable per-cell with manifest verification. TFT ingestion verifies integrity before accepting a row. | council r1 (critical) |
| RSI2-16 | **TFT missingness policy.** Every feature value carries provenance: `primary` / `fallback:<citation>` / `blocked`. Fallbacks require a provenance citation (e.g., M30 spread ← M15, per existing precedent). Features with <80% coverage in a cohort are EXCLUDED from mining for that cohort — reported on the profile, never silent. All scorecard cohort denominators state their feature-coverage basis. Carry-blocked features never proxy silently. | council r1 (critical) |

**Core requirements (revised where noted):**

| REQ | Requirement | Origin |
|---|---|---|
| RSI2-1 | **Per-trade emission.** The v2 runner records every trade (entry/exit ts, side, outcome R, MFE/MAE, cell identity) to durable per-trade artifacts under the RSI2-15 integrity contract. Aggregates-only storage is a spec breach. | R1 (negative finding) |
| RSI2-2 | **B0 coverage audit (read-only).** Enumerate all past candidate cells; classify each exactly-replayable / approximate / lost, citing the recorded freeze (run_config_md5, seeds, anchors). Output: coverage manifest. Coverage % (reported everywhere) = exactly-replayable cells / enumerated cells. | Q1 + R5 |
| RSI2-3 | **Retro replay.** Deterministically re-run exactly-replayable cells only; approximate/lost cells never enter the TFT (no flagged-approximate rows — stricter than v1.0.0 per council all-attempts/no-taint concern); coverage % published with every mined report. | Q1 (Owner); council r1 |
| RSI2-4 | **Trade Feature Table (TFT).** One row per trade, features per v1.0.0 list (session, day-of-week, entry hour, ATR tercile, ATR-vs-SMA20, spread percentile, HTF alignment, VWAP-255 premium/discount, RSI state, ADX, streaks) under the RSI2-16 missingness policy. **Contract versioned (`tft_trade_v1`); consumer-compatibility tests for both consumers (mining job, filter lab) are a B1 exit gate.** | intent 15:45Z; R2; council r1 (rework) |
| RSI2-5 | **Mining job.** Aggregate TFT outcomes by feature splits; minimum cohort ≥30 trades/split, ≥100/cohort; H1/H2 flag per RSI2-14 definition; null calibration mandatory per RSI2-14. Output: ranked loser/survivor profile + calibration-passing anomalies pushed to the backlog **with provenance** (cells, windows, counts, partitions). Mining is hypothesis-generation only. | intent 15:45Z; council r1 |
| RSI2-6 | **Backlog v2.** Source classes (MINED/ADVERSARIAL/STYLE-LENS/EXTERNAL/OWNER), tuple-novelty gate, consensus-prior "why here, why now" requirement, diversity quotas (≤30% one source class, ≤30% one factor family, ≤3 shared-factor hypotheses per cycle per RSI2-14). Pre-registration enforced; verdicts write back to findings-ledger v2 schema (source class, novelty id, partition record, conversion links, quarantine refs). | intent 15:45Z; R4 |
| RSI2-7 | **Filter lab (conversion definition tightened v1.1.0).** Composable remove-only predicates over the TFT; greedy forward selection on the discovery partition; depth ≤3; every intermediate logged. **A conversion = paired same-cell comparison where OOS expectancy on the evaluation partition flips negative→positive with Δ ≥ +0.10R, floors intact (R:R floor hash unchanged), ≥30 OOS trades, on an eligibility population locked at cycle start.** ALL attempted conversions are reported including failures (mortality denominator). Inert filter stacks loudly reported. | intent 15:45Z; council r1 (critical) |
| RSI2-8 | **Style-lens templates.** SIX lenses as before (cross-sectional FX with carry legs data-blocked, regime switching, vol structure, session/microstructure, stat-arb pairs, seasonal/calendar with multiple-testing guards) — **but B4 implements a ONE-LENS PILOT (regime switching) with explicit go/no-go gates and adapter contracts before the remaining five.** | intent 15:45Z; council r1 (rework) |
| RSI2-9 | **Progression scorecard (meta-test operationalized v1.1.0).** Per cycle: qualifiers/100 cells (denominator = all cells tested that cycle); corpse-coverage % (RSI2-2 formula); conversions + mortality (RSI2-7 all-attempts); findings promoted; compute spent. **Meta-test:** each cycle, MINED-arm and prior-source-arm hypotheses receive EQUAL testing budget (matched allocation; shortfalls recorded, never silently uneven); **survival endpoint** = passes pre-registered floors at first evaluation; **decision statistic** = MINED survival rate − prior survival rate with exact binomial 95% CI; **re-decide trigger (retaining N=3)** = at end of cycle 3, if the CI upper bound for the difference is < 0 (MINED cannot be credibly better), the scorecard flags THESIS-NOT-SUPPORTED and the approach is re-decided with Owner. Numbers reported every cycle regardless. Quarterly process retro (owner: Ava). | intent 15:45Z; Q2; council r1 (critical) |
| RSI2-10 | **v1 baseline reproduction (elevated from inferred v1.1.0).** **Anchor set enumerated:** the 8 recorded baseline cells (kz-adx, dc-rsi, sq-vol, lbo × IS/OOS; anchors pinned from `data/rsi/cycle-003-review.json`, exact-reproduction precedent `data/rsi/cycle-005-baseline-regression.json`). 0-tolerance on trade count, expectancy_r, profit_factor, bars_used per cell, per cycle. Container lineage: `ayumi-rsi-runner:rin-verify` or recorded successor digest. Per-trade artifacts are permitted ADDITIONS; aggregates must match exactly. Factory-cell reproduction rides the B0 manifest with a ≥5% exact-match spot-check sample. **Status: pending Owner approval at handoff (this approval converts the last inferred origin to owner-approved).** | council r1 (critical); cycle-5 precedent (T1) |
| RSI2-11 | **Tier C enablement** (knowledge feeds only, per §2) lands shortly after core (B1–B3+B5) as its own wave with a Owner data-source approval gate at dispatch. | intent 15:53Z; council r1 (contradiction resolved) |
| RSI2-12 | **Roster freeze.** Auto-enable stays capped at 11, no new auto-enables until the first v2 cycle report; lift is Owner's call. | intent 15:53Z |
| RSI2-13 | **Governance unchanged.** Proposals-only autonomy; Owner owns R:R floor (1.5), go/no-go gates, windows/D1, promotions. Fail-loud over silent fallback in all new paths. | v1 chain; intent 15:49Z |

## 4. Non-functional requirements

- **NFR-1 Determinism:** identical inputs+envs → byte-identical trade records (inert-identity discipline extended to per-trade artifacts).
- **NFR-2 Resource discipline:** factory spec 6.2 caps; retro replay ≤1 working day wall-clock at ≤6 workers.
- **NFR-3 Auditability:** every mined claim cites cells+windows+counts+partitions; every backlog entry cites its source node; every conversion cites before/after artifacts.

## 5. Architecture + rationale

```mermaid
flowchart LR
  Desk[Desk backlog v2\nsource classes + novelty gate] -->|hypotheses| Factory[Factory / RSI cycles\npre-registration, floors]
  Factory -->|per-trade records| TFT[Trade Feature Table\ntft_trade_v1 + provenance]
  TFT --> Mine[Stage 1 corpse mining\nnull-calibrated, H1/H2]
  Mine -->|calibration-passing anomalies| Desk
  TFT --> Lab[Stage 3 filter lab\ncomposition <=3, remove-only]
  Lab -->|conversions all-attempts| Ledger[findings ledger v2]
  Factory --> Score[Stage 5 scorecard\nmeta-test N=3, fixed denominators]
  Mine --> Score
  FW[Temporal firewall\ndiscovery / registration / evaluation] -.governs.-> Mine
  FW -.governs.-> Lab
```

**Rationale.** One feature table feeds two consumers so evidence and validation share a single source of truth — versioned so a semantics change is a contract event, not silent rework. Filters-remove-only keeps composition from becoming hidden optimization; the temporal firewall keeps discovery and validation from reusing the same evidence (the council's core catch). The scorecard's meta-test makes "are we getting smarter" an empirical question with a pre-registered decision statistic and a kill-line, not a feeling.

## 6. Interfaces, integrations, data

| Dependency | Owner | Contract |
|---|---|---|
| Deep CSV exports | Ayumi data lane | filename-mismatch defect fixed before B1 depends on it |
| DuckDB live history | ayumi-engine (writer) | read via documented copy-then-read; never touch live writer |
| Spread tables | Ayumi data lane | M30 gaps: lane-local M15 fallback WITH provenance citation per RSI2-16 |
| Research Desk | Ava | backlog schema extends additively |
| Findings ledger v1 | Ava | schema v2 additive; retest clock preserved |
| Tier C knowledge feeds | Ava → **Owner approval gate** | sources named at B7 dispatch; no market-data vendors (§2) |
| Carry rate data | — | **data-blocked**; cross-sectional lens runs momentum-only until sourced |

## 7. Implementation strategy — slices with owners, recovery, escalation (v1.1.0)

| # | Slice | Owner | Deliverable contract | Recovery / escalation | Depends |
|---|---|---|---|---|---|
| B0 | Coverage audit | Satsuki (research lane) | coverage manifest JSON (enumerated cells × classification × freeze citation) | resumable cursor; escalate to Ava on enumeration ambiguity | — |
| B1 | Per-trade emission + replay runner + TFT builder | Tsubaki (via Reina sprint) | runner + `tft_trade_v1` + manifests + **consumer-compatibility exit gate** | corrupt-cell quarantine; escalate via Reina→Ava | B0 |
| B2 | Mining job + backlog v2 intake | Satsuki design + Tsubaki build | calibrated profile generator + intake API | quarantine list; escalate stats questions to Ava | B1 |
| B3 | Filter lab + conversion tracking | Tsubaki | composition runner + conversion ledger (all-attempts) | per-cell halt on partition violation (fail-loud) | B1 |
| B4 | Style-lens: ONE-lens pilot then fan | Satsuki (pilot gate) → Tsubaki | pilot report w/ go/no-go, then 5 adapters | pilot fail → re-scope with Owner, not silent drop | B2 |
| B5 | Scorecard + meta-test | Tsubaki | per-cycle auto-emit + decision-statistic CI | missing data → explicit `insufficient` row, never blank | B1 |
| B6 | v2 runner integration + v1 regression gate | Tsubaki + Rin review | exact-reproduction gate wired per-cycle | gate red = block cycle, defect card | B1–B3 |
| B7 | Tier C feeds | Ava (+ Owner source gate) | approved-source digest wiring | unapproved source = not wired, full stop | B5 |

Sizing ~20–26 SP post-revision → decompose to ≤3 SP cards at HR38 sprint planning.

## 8. Edge cases & failure/recovery

- **Replay mismatch:** halt cell, quarantine, defect card — no approximate rows in TFT (RSI2-3).
- **Artifact corruption:** quarantine dir + cell halt + manifest-verified resume (RSI2-15).
- **Mining produces no calibration-passing split:** honest "corpse pile too homogeneous" report; pivot to forward-emitted trades.
- **Meta-test fails at N=3:** THESIS-NOT-SUPPORTED flag; re-decide with Owner; infrastructure retains value.
- **Conversion mortality rising:** the scorecard's overfit alarm; response is tighter correlation caps, not more depth.
- **Partition violation detected (evaluation window touched by discovery tooling):** fail-loud cycle block, defect card, affected hypotheses quarantined pending re-partitioning.
- **Data admission failures:** fail-loud retry-on-next-tick; no silent CSV fallbacks.

## 9. Test strategy & acceptance criteria

- **Unit:** TFT feature computation vs hand fixtures; novelty-gate tuple logic; remove-only invariant; **partition immutability** (mutation attempt fails); provenance-flag rules.
- **Determinism:** byte-identical re-run (NFR-1); v1 anchor-set 0-tolerance regression per cycle (RSI2-10).
- **Integration:** B1 end-to-end on one wave slice: replay → manifest verify → TFT → calibrated profile with coverage %.
- **Statistical (property tests on synthetic TFTs):** calibration gate rejects planted noise at expected rate; H1/H2 flag correctness; conversion minimum-effect boundary; meta-test CI behavior under planted effects.
- **Owner-verifiable:** S3 meta-test verdict review; roster-freeze lift; tier C source approval; RSI2-10 anchor-set approval.

## 10. Assumptions ledger

| # | Assumption | Status |
|---|---|---|
| A1 | Deterministic replay achievable for a material subset | **open** — B0 answers; graceful degradation to forward-only |
| A2 | Compute envelope holds | resolved (R3, artifact-timed) |
| A3 | Feature inputs available from existing data | resolved (R2) with RSI2-16 missingness policy; carry blocked |
| A4 | Mined splits clear calibration often enough to feed the backlog | **open** — first mining run is the test (S1); zero-pass is a valid honest outcome |
| A5 | Filter depth ≤3 bounds overfit under firewall+calibration | **open** — monitored via conversion mortality |

## 11. Open questions

None blocking. A1/A4/A5 are tracked empirical unknowns with named mechanisms (B0, S1, mortality rate).
