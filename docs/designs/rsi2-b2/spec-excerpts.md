# Verbatim spec excerpts — B2 design evidence (card cbb10b9a)

Source: `docs/specs/ayumi-rsi-cycle-v2-1.1.0.md`, Ayumi repo, committed @ `850def7f` (pointer `bfe84e23`).
Line numbers from the committed file (grep-verified). Quoted verbatim, unmodified.

## RSI2-14 — Temporal firewall (line 56)

> **Temporal firewall.** Every hypothesis records three partitions at intake: (a) **discovery window** — data the anomaly was mined/selected on; (b) **registration** — intake timestamp + frozen gates; (c) **evaluation windows** — untouched fresh holdouts never used in any prior mining, selection, or filter-ranking step. Greedy filter selection (RSI2-7) ranks on the discovery partition ONLY; conversion verdicts read the evaluation partition ONLY. Partition assignments are immutable per hypothesis. **Mandatory null calibration:** a mined split may enter the backlog only if its permutation null (within its mining batch, ≥1000 permutations or exact where computable) gives family-wise p < 0.05. **H1/H2 defined:** chronological halves of the discovery window; a split is H1/H2-stable only if direction agrees in both halves. **Replication gate:** no finding reaches STABLE-CONFIRMED without replication in ≥1 independent cell (different symbol or non-overlapping window). **Correlation cap:** ≤3 hypotheses per cycle may share any factor family (extends the 30% source quota). **Quarantine:** mined tuples that fail calibration are quarantined; re-registration requires recorded new evidence (reask discipline). | council r1 (critical ×2); intent 15:45Z |

## RSI2-5 — Mining job (line 68)

> **Mining job.** Aggregate TFT outcomes by feature splits; minimum cohort ≥30 trades/split, ≥100/cohort; H1/H2 flag per RSI2-14 definition; null calibration mandatory per RSI2-14. Output: ranked loser/survivor profile + calibration-passing anomalies pushed to the backlog **with provenance** (cells, windows, counts, partitions). Mining is hypothesis-generation only. | intent 15:45Z; council r1 |

## RSI2-6 — Backlog v2 (line 69)

> **Backlog v2.** Source classes (MINED/ADVERSARIAL/STYLE-LENS/EXTERNAL/OWNER), tuple-novelty gate, consensus-prior "why here, why now" requirement, diversity quotas (≤30% one source class, ≤30% one factor family, ≤3 shared-factor hypotheses per cycle per RSI2-14). Pre-registration enforced; verdicts write back to findings-ledger v2 schema (source class, novelty id, partition record, conversion links, quarantine refs). | intent 15:45Z; R4 |

## Supporting requirements (quoted in the design doc §0–§12)

- **RSI2-3** (retro replay, verbatim fragment): "coverage % published with every mined report."
- **RSI2-4** (TFT): "**Contract versioned (`tft_trade_v1`); consumer-compatibility tests for both consumers (mining job, filter lab) are a B1 exit gate.**"
- **RSI2-16** (missingness): "Features with <80% coverage in a cohort are EXCLUDED from mining for that cohort — reported on the profile, never silent. All scorecard cohort denominators state their feature-coverage basis. Carry-blocked features never proxy silently."
- **§6 interface rows:** "Research Desk | Ava | backlog schema extends additively" · "Findings ledger v1 | Ava | schema v2 additive; retest clock preserved"
- **§8 failure rows:** "Mining produces no calibration-passing split: honest 'corpse pile too homogeneous' report; pivot to forward-emitted trades." · "Partition violation detected (evaluation window touched by discovery tooling): fail-loud cycle block, defect card, affected hypotheses quarantined pending re-partitioning."
- **§9 test items used:** "novelty-gate tuple logic" · "partition immutability (mutation attempt fails)" · "calibration gate rejects planted noise at expected rate; H1/H2 flag correctness" · "byte-identical re-run (NFR-1)"
- **§10 A4:** "Mined splits clear calibration often enough to feed the backlog | **open** — first mining run is the test (S1); zero-pass is a valid honest outcome"
