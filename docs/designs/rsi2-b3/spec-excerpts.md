# B3 spec-excerpts — verbatim citations (docs/specs/ayumi-rsi-cycle-v2-1.1.0.md)

All quotations below are VERBATIM from the committed file (159 lines; unchanged since the spec of record commits `850def7f`/`bfe84e23`, verified `git diff --stat 3be77b53..HEAD` → empty for `docs/specs/` and `scripts/rsi_v2/`). Line numbers are from the committed file. Emphasis (bold) is in the original.

---

## Primary requirements this design implements

**RSI2-7 (line 70) — the filter lab + the tightened conversion definition (primary source):**

> | RSI2-7 | **Filter lab (conversion definition tightened v1.1.0).** Composable remove-only predicates over the TFT; greedy forward selection on the discovery partition; depth ≤3; every intermediate logged. **A conversion = paired same-cell comparison where OOS expectancy on the evaluation partition flips negative→positive with Δ ≥ +0.10R, floors intact (R:R floor hash unchanged), ≥30 OOS trades, on an eligibility population locked at cycle start.** ALL attempted conversions are reported including failures (mortality denominator). Inert filter stacks loudly reported. | intent 15:45Z; council r1 (critical) |

**RSI2-14 (line 56) — temporal firewall (governs selection AND conversion):**

> | RSI2-14 | **Temporal firewall.** Every hypothesis records three partitions at intake: (a) **discovery window** — data the anomaly was mined/selected on; (b) **registration** — intake timestamp + frozen gates; (c) **evaluation windows** — untouched fresh holdouts never used in any prior mining, selection, or filter-ranking step. Greedy filter selection (RSI2-7) ranks on the discovery partition ONLY; conversion verdicts read the evaluation partition ONLY. Partition assignments are immutable per hypothesis. **Mandatory null calibration:** a mined split may enter the backlog only if its permutation null (within its mining batch, ≥1000 permutations or exact where computable) gives family-wise p < 0.05. **H1/H2 defined:** chronological halves of the discovery window; a split is H1/H2-stable only if direction agrees in both halves. **Replication gate:** no finding reaches STABLE-CONFIRMED without replication in ≥1 independent cell (different symbol or non-overlapping window). **Correlation cap:** ≤3 hypotheses per cycle may share any factor family (extends the 30% source quota). **Quarantine:** mined tuples that fail calibration are quarantined; re-registration requires recorded new evidence (reask discipline). | council r1 (critical ×2); intent 15:45Z |

**S2 (line 35) — success definition restating the conversion clauses:**

> - **S2.** Within the first 3 v2 cycles, ≥1 family cell is **converted** — defined exactly in RSI2-7: OOS expectancy on the untouched evaluation partition flips negative→positive with **Δ ≥ +0.10R minimum effect**, floors intact, ≥30 OOS trades, paired same-cell comparison, eligibility population locked at cycle start, and ALL attempted conversions reported (failures included, giving the mortality denominator). Honest failure to convert is reported with diagnosis.

## Adjacent requirements B3 builds on / interfaces with

**RSI2-4 (line 67) — the TFT contract + the both-consumer exit gate (B3 is the second consumer; its gate test does not exist yet — B3-1 adds it):**

> | RSI2-4 | **Trade Feature Table (TFT).** One row per trade, features per v1.0.0 list (session, day-of-week, entry hour, ATR tercile, ATR-vs-SMA20, spread percentile, HTF alignment, VWAP-255 premium/discount, RSI state, ADX, streaks) under the RSI2-16 missingness policy. **Contract versioned (`tft_trade_v1`); consumer-compatibility tests for both consumers (mining job, filter lab) are a B1 exit gate.** | intent 15:45Z; R2; council r1 (rework) |

**RSI2-5 (line 68) — mining job (upstream producer of the lab's hypotheses):**

> | RSI2-5 | **Mining job.** Aggregate TFT outcomes by feature splits; minimum cohort ≥30 trades/split, ≥100/cohort; H1/H2 flag per RSI2-14 definition; null calibration mandatory per RSI2-14. Output: ranked loser/survivor profile + calibration-passing anomalies pushed to the backlog **with provenance** (cells, windows, counts, partitions). Mining is hypothesis-generation only. | intent 15:45Z; council r1 |

**RSI2-6 (line 69) — backlog v2 (the lab's input store; verdict write-back target):**

> | RSI2-6 | **Backlog v2.** Source classes (MINED/ADVERSARIAL/STYLE-LENS/EXTERNAL/OWNER), tuple-novelty gate, consensus-prior "why here, why now" requirement, diversity quotas (≤30% one source class, ≤30% one factor family, ≤3 shared-factor hypotheses per cycle per RSI2-14). Pre-registration enforced; verdicts write back to findings-ledger v2 schema (source class, novelty id, partition record, conversion links, quarantine refs). | intent 15:45Z; R4 |

**RSI2-9 (line 72) — scorecard consumes the mortality denominator B3 produces:**

> | RSI2-9 | **Progression scorecard (meta-test operationalized v1.1.0).** Per cycle: qualifiers/100 cells (denominator = all cells tested that cycle); corpse-coverage % (RSI2-2 formula); conversions + mortality (RSI2-7 all-attempts); findings promoted; compute spent. **Meta-test:** each cycle, MINED-arm and prior-source-arm hypotheses receive EQUAL testing budget (matched allocation; shortfalls recorded, never silently uneven); **survival endpoint** = passes pre-registered floors at first evaluation; **decision statistic** = MINED survival rate − prior survival rate with exact binomial 95% CI; **re-decide trigger (retaining N=3)** = at end of cycle 3, if the CI upper bound for the difference is < 0 (MINED cannot be credibly better), the scorecard flags THESIS-NOT-SUPPORTED and the approach is re-decided with Owner. Numbers reported every cycle regardless. Quarterly process retro (owner: Ava). | intent 15:45Z; Q2; council r1 (critical) |

**RSI2-13 (line 76) — governance + the fail-loud rule:**

> | RSI2-13 | **Governance unchanged.** Proposals-only autonomy; Owner owns R:R floor (1.5), go/no-go gates, windows/D1, promotions. Fail-loud over silent fallback in all new paths. | v1 chain; intent 15:49Z |

## Scope constraint on composition

**§2 non-goals (line 47):**

> - No parameter re-tuning inside filter composition.

## Architecture + rationale (§5)

**Flow (lines 92–93, verbatim including the mermaid escapes):**

>   TFT --> Lab[Stage 3 filter lab\ncomposition <=3, remove-only]
>   Lab -->|conversions all-attempts| Ledger[findings ledger v2]

**Rationale (line 100):**

> **Rationale.** One feature table feeds two consumers so evidence and validation share a single source of truth — versioned so a semantics change is a contract event, not silent rework. Filters-remove-only keeps composition from becoming hidden optimization; the temporal firewall keeps discovery and validation from reusing the same evidence (the council's core catch). The scorecard's meta-test makes "are we getting smarter" an empirical question with a pre-registered decision statistic and a kill-line, not a feeling.

## Failure/recovery rows governing B3 behavior (§8)

**Line 135:**

> - **Conversion mortality rising:** the scorecard's overfit alarm; response is tighter correlation caps, not more depth.

**Line 136 — the partition-violation behavior B3 must implement verbatim (fail-loud cycle block):**

> - **Partition violation detected (evaluation window touched by discovery tooling):** fail-loud cycle block, defect card, affected hypotheses quarantined pending re-partitioning.

**Line 133 — the honest-zero posture B3 mirrors for empty cycles:**

> - **Mining produces no calibration-passing split:** honest "corpse pile too homogeneous" report; pivot to forward-emitted trades.

## Test-strategy items B3's red-side proofs map to (§9)

**Line 141:**

> - **Unit:** TFT feature computation vs hand fixtures; novelty-gate tuple logic; remove-only invariant; **partition immutability** (mutation attempt fails); provenance-flag rules.

**Line 144:**

> - **Statistical (property tests on synthetic TFTs):** calibration gate rejects planted noise at expected rate; H1/H2 flag correctness; conversion minimum-effect boundary; meta-test CI behavior under planted effects.

## Assumptions + open questions touching B3

**A5 (line 155) — depth is an EMPIRICAL bet monitored by the mortality B3 emits:**

> | A5 | Filter depth ≤3 bounds overfit under firewall+calibration | **open** — monitored via conversion mortality |

**NFR-3 (line 82) — every conversion cites before/after artifacts:**

> - **NFR-3 Auditability:** every mined claim cites cells+windows+counts+partitions; every backlog entry cites its source node; every conversion cites before/after artifacts.

**§11 (line 159):**

> None blocking. A1/A4/A5 are tracked empirical unknowns with named mechanisms (B0, S1, mortality rate).

---

## Orchestrator ruling reused (NOT spec text — provenance: card cbb10b9a-0d8e-4ebb-bfbd-886778cd877b, comment by Ava 2026-11-24, workboard metadata)

**Q3 ruling on evaluation partitions (encoded in `partitions.check_evaluation_source`; B3 enforces it at lock AND attempt time):**

> Q3 evaluation windows — RULING: evaluation partitions = (a) exactly-replayable B0 cells NOT used in discovery, plus (b) fresh live-emitted trades (B1a) as they accumulate — live trades are the cleanest untouched holdouts; B0-approximate cells may NEVER serve as evaluation (unprovable disjointness). This also fixes the OOS-anchor direction: hold-and-classify (matches my recommendation to Owner, decision still his formally).

## v1.1.0 changelog line confirming the conversion-tightening origin (line 18, excerpt)

> tightened conversion AC (minimum effect, locked population, paired, all-attempts)
