# RSI v2 B2 — Mining Job + Backlog v2 Intake: Implementation Design

**Card:** cbb10b9a-0d8e-4ebb-bfbd-886778cd877b (design half of slice B2; Tsubaki builds, Satsuki designed)
**Designer:** Satsuki (research lane) · 2026-11-24 · Spec of record: `docs/specs/ayumi-rsi-cycle-v2-1.1.0.md` @ main `bfe84e23` (repo HEAD `43a2ae4b`)
**Status:** DESIGN — awaiting orchestrator (Ava) review. Read-only research; no code was changed. All spec quotations are verbatim (line numbers from the committed file).

---

## 0. Sources read (verified before designing)

| Source | Where | Note |
|---|---|---|
| Spec §3 RSI2-5, RSI2-6, RSI2-14 (plus RSI2-3/4/7/9/15/16, §6, §8, §9) | `/home/<user>/projects/Ayumi/docs/specs/ayumi-rsi-cycle-v2-1.1.0.md` (159 lines, committed @ `850def7f`, pointer update `bfe84e23`) | verbatim excerpts in Appendix A and in `spec-excerpts.md` |
| `scripts/rsi_v2/contract.py` | Ayumi repo, main | `tft_trade_v1` read contract: `open_tft`, `iter_rows`, `cohort_coverage`, `excluded_features`, `REQUIRED_TRADE_FIELDS`, `COVERAGE_FLOOR = 0.80`, `TftContractError` |
| `scripts/rsi_v2/tft.py` | Ayumi repo, main | builder: integrity-verified ingestion, per-cohort (= per cell) coverage/exclusion, `tft_header.json` + `tft_trade_v1.jsonl` |
| `scripts/rsi_v2/b0_gate.py` | Ayumi repo, main | fail-closed B0 gate; `ayumi-b0-coverage-manifest-v1` schema; cycle-005 precedent certifies exactly the 8 anchor cells |
| B1 postmortem | `/home/<user>/.openclaw/workspace/data/bqes2/604bc6e7-af8d-45f5-9ce2-768c15c064aa/postmortem.md` | **path note:** the card pointed at the Ayumi repo; the mirrored copy lives in the workspace repo (B1 worktree has a copy too). 8,316-row real TFT / 8 cohorts; `spread_percentile` blocked 0%-coverage everywhere; HTF flags `fallback:htf-h1-from-frozen-csv(seam-refused)`; OOS anchor drift finding (bars_used +8, dc-rsi@OOS +1 trade) |
| `scripts/rsi_v2/features.py` (keys only) | Ayumi repo, main | `FEATURE_KEYS` (17 value fields), `PROVENANCE_KEYS` (11 groups) — the mining split vocabulary |

---

## 1. Scope and design principles

B2 = two deliverables from one design: **(1) the mining job** (RSI2-5) — aggregate TFT outcomes by feature splits under cohort minimums, H1/H2 flags, and the mandatory RSI2-14 null calibration, emitting a ranked loser/survivor profile plus calibration-passing anomalies **with provenance**; and **(2) backlog v2 intake** (RSI2-6) — source classes, tuple-novelty gate, consensus-prior requirement, diversity quotas, enforced pre-registration, and verdict write-back to findings-ledger v2.

Load-bearing principles (each traceable to spec text):

1. **Hypothesis-generation only.** RSI2-5: "Mining is hypothesis-generation only." The mining job's ONLY writes are: the profile artifact, intake records, quarantine records, and the partition registry. It never writes factory config, strategy parameters, or anything the runner consumes. This is a structural constraint in the build (no import path from `rsi_v2.mining*` to strategy/runner modules; enforced by a test that asserts the import graph).
2. **Contract-strict reads.** RSI2-4: "**Contract versioned (`tft_trade_v1`); consumer-compatibility tests for both consumers (mining job, filter lab) are a B1 exit gate.**" The mining job reads TFT **only** through `rsi_v2.contract` (`open_tft` → `iter_rows`, consulting `cohort_coverage`/`excluded_features` per cohort). No direct JSONL parsing anywhere in B2 — same rule the B1 mining fixture demonstrates.
3. **Fail-loud everywhere** (RSI2-13: "Fail-loud over silent fallback in all new paths."). Every refusal names what was refused and why; nothing is silently skipped.
4. **Determinism** (NFR-1: "identical inputs+envs → byte-identical trade records"): the profile must re-run byte-identical. Permutation draws use version-stable stdlib `random.Random(seed)` (not numpy generators), iteration is sorted everywhere, JSON is emitted `sort_keys=True` through `artifacts.write_json_atomic`/`write_atomic` (B1's proven helpers).
5. **Honest nulls.** RSI2-16 forbids silent proxies and mandates reporting exclusions; §8 mandates an honest "corpse pile too homogeneous" report when nothing passes calibration. Zero-pass is a valid outcome (§10 A4).

---

## 2. Module layout (what Tsubaki adds)

All new modules live beside the B1 surfaces in `scripts/rsi_v2/` and import B1 only through existing public entry points (`contract`, `artifacts`, `b0_gate`, `features`). No B1 file is modified except `contract.py`-adjacent **test** additions (the consumer-conformance test for the mining consumer, per RSI2-4's exit-gate intent).

```
scripts/rsi_v2/
  partitions.py        # RSI2-14 operationalization: discovery spans, H1/H2 split,
                       #   partition registry (shared with B3), disjointness checks
  mining.py            # split enumeration + cohort aggregation + cohort minimums
  calibration.py       # permutation/exact null + family-wise max-T (RSI2-14)
  profile.py           # ayumi-rsi-profile-v1 writer (ranked profile + provenance)
  backlog_intake.py    # RSI2-6 intake API: source classes, novelty gate,
                       #   consensus-prior, quotas, pre-registration freeze
  ledger_v2.py         # findings-ledger v2 additive records + verdict write-back
  mine.py              # thin CLI wrapper: --tft-dir --out-dir --seed --config
tests/unit/rsi_v2/
  test_partitions.py   # immutability, boundary determinism, disjointness refusal
  test_mining.py       # cohort minimums, split enumeration, exclusion consultation
  test_calibration.py  # property tests: planted noise rejected at expected rate
  test_profile.py      # schema conformance, byte-identical re-run
  test_backlog_intake.py  # novelty/quotas/preregistration/quarantine/reask
  test_ledger_v2.py    # additive schema, verdict write-back, retest clock preserved
```

Dependency direction (no cycles): `partitions` ← `mining` ← `calibration` ← `profile`; `backlog_intake` ← `ledger_v2` + `partitions` (registry). Nothing downstream imports `profile`. Estimated sizes: partitions ~200 LOC, mining ~260, calibration ~220, profile ~200, backlog_intake ~300, ledger_v2 ~160, mine.py CLI ~60 — comfortably inside the ≤3 SP decomposition in §10.

---

## 3. Data flows

```mermaid
flowchart TD
  TFT[tft_trade_v1 table\nheader + jsonl] -->|contract.open_tft / iter_rows\nno schema bypass| PART[partitions.py:\ndiscovery units + H1/H2]
  PART --> MINE[mining.py:\nsplit aggregation,\ncohort minimums]
  MINE --> CAL[calibration.py:\npermutation null,\nfamily-wise max-T]
  CAL --> PROF[profile.py:\nayumi-rsi-profile-v1\nranked loser/survivor]
  PROF -->|calibration-passing anomalies\nwith provenance| INTAKE[backlog_intake.py:\nnovelty gate, consensus-prior,\nquotas, pre-registration]
  INTAKE --> REG[partition_registry.json:\ndiscovery + evaluation spans,\nimmutable per hypothesis]
  INTAKE --> LED[ledger_v2.py:\nfindings-ledger v2 records]
  REG -.evaluation-window\ndisjointness check.-> INTAKE
  HDR[tft_header.json coverage] -.excluded features\nper cohort.-> MINE
  B0[B0 coverage manifest\nwhen it lands] -.coverage %.-> PROF
  Q[zombie path: any write to\nfactory/strategy config] -.forbidden\n(structural test).-> MINE
```

Step narrative:

1. **Ingest.** `mine.py` opens the TFT via `contract.open_tft(tft_dir)` and iterates `contract.iter_rows` with validation on. The header's `coverage` and `excluded_features` are consulted **per cohort before any split uses that cohort** (contract requirement: consumers that skip this check are not conforming consumers). Features excluded for a cohort contribute no splits there and are reported on the profile.
2. **Partition.** `partitions.discovery_units(rows, header)` derives discovery units and H1/H2 halves per §4 below, and loads/appends the shared partition registry (`data/rsi/partition_registry.json`, path configurable; schema `ayumi-partition-registry-v1`).
3. **Aggregate.** `mining.aggregate(rows, config)` enumerates splits per cohort, enforces cohort minimums (≥100 trades/cohort, ≥30 trades/split), and computes per-split statistics.
4. **Calibrate.** `calibration.run(split_stats, seed, n_perm)` computes the batch permutation null and family-wise p per split (§6). Splits failing p < 0.05 are quarantined-listed; passing ones become anomaly candidates.
5. **Profile.** `profile.write(...)` emits `ayumi-rsi-profile-v1` (§7): ranked loser/survivor sections, per-split records with raw + family-wise p, honest exclusion/below-minimum/homogeneous reports, and B0-derived coverage % when the manifest exists.
6. **Intake.** Calibration-passing anomalies are handed to `backlog_intake.register(...)` (§8): novelty gate → consensus-prior → partition freeze + evaluation disjointness → cycle quotas → pre-registration completeness → append-only registration; verdicts later write back through `ledger_v2`.

---

## 4. Partition derivation for TFT rows (RSI2-14 operationalization)

Spec verbatim (RSI2-14, lines 56): "**Temporal firewall.** Every hypothesis records three partitions at intake: (a) **discovery window** — data the anomaly was mined/selected on; (b) **registration** — intake timestamp + frozen gates; (c) **evaluation windows** — untouched fresh holdouts never used in any prior mining, selection, or filter-ranking step. Greedy filter selection (RSI2-7) ranks on the discovery partition ONLY; conversion verdicts read the evaluation partition ONLY. Partition assignments are immutable per hypothesis." … "**H1/H2 defined:** chronological halves of the discovery window; a split is H1/H2-stable only if direction agrees in both halves."

**How this maps onto TFT rows:**

- **Discovery partition = the mined TFT itself, per cohort (= cell).** Every row in a `tft_trade_v1` table was, by construction, part of the data mining ranks on; there is no "mining-only half" inside a replayed cell beyond the H1/H2 split below. For each cohort the discovery span is the conservative time interval `[min(entry_ts), max(exit_ts)]` over its rows, recorded per cell with its `window` label (rows carry `window`, e.g. `IS`/`OOS`), its `trades_sha256`, and its B0 gate source (from the TFT header's `cells` records).
- **H1/H2 halves.** Per cohort, boundary = the temporal midpoint of the discovery span: `boundary_ts = first_entry_ts + (last_entry_ts − first_entry_ts) / 2` (integer floor to seconds). `H1 = entry_ts < boundary_ts`, `H2 = entry_ts ≥ boundary_ts` (boundary trades in H2 — documented tie-break, deterministic). Spec says halves of the *window*, not halves of the *trade count*, so a timestamp midpoint — not a median-of-rows — is the faithful reading. A cohort where either half has <30 trades (the split minimum) gets `h1_h2_flag = "insufficient-halves"`; it can never be flagged stable.
- **Registration partition.** Assigned at intake time: `{intake_ts_utc, frozen gate hashes}` — the R:R floor hash, config hash, and population lock are hashed from the intake payload (§8). Not derived from rows.
- **Evaluation windows.** Never derived from the mined TFT. They come from the caller (Desk/B4/B3) and must be **disjoint from every recorded discovery span** (this hypothesis's and any prior mining/selection/ranking span — spec: "never used in any prior mining, selection, or filter-ranking step"). The shared `partition_registry.json` is the single place recording every span ever used for mining/selection/ranking; intake refuses (fail-loud, naming the overlapping span) if a proposed evaluation window intersects any of them. Registry writes are append-only with per-hypothesis records; §9's "partition immutability (mutation attempt fails)" is a unit test on this file's record model.
- **Immutability.** A hypothesis's partition record is content-hashed into its pre-registration record (`partition_sha256`). Any later mutation of the registry entry breaks that hash → loud failure, quarantine of affected hypotheses pending re-partitioning (spec §8).

---

## 5. Mining core: cohorts, splits, minimums (RSI2-5)

Spec verbatim (RSI2-5, line 68): "**Mining job.** Aggregate TFT outcomes by feature splits; minimum cohort ≥30 trades/split, ≥100/cohort; H1/H2 flag per RSI2-14 definition; null calibration mandatory per RSI2-14. Output: ranked loser/survivor profile + calibration-passing anomalies pushed to the backlog **with provenance** (cells, windows, counts, partitions). Mining is hypothesis-generation only."

- **Split axes** = the 11 categorical derivations in `PROVENANCE_KEYS` (session, day_of_week, entry_hour, atr_tercile, atr_vs_sma20, spread_percentile, htf_alignment, vwap255, rsi_state, adx, streak), split on each observed categorical value of the corresponding `FEATURE_KEYS` fields (`entry_hour` → the 24 hourly values; `atr_vs_sma20`/`vwap255`/`streak` → the categorical state fields). Continuous raw values (atr14, rsi14, adx14, …) are reported but not split axes — B1's feature design already provides the categorical derivations, and inventing new bins in the miner would be discretionary selection, exactly what the firewall guards against. No re-binning of `entry_hour` (24 values as-is): the family-wise calibration in §6 pays the multiple-testing cost honestly. *(Ambiguity Q7 flagged — §12.)*
- **A split** = `(cohort_id, feature_group, value, direction)` where direction ∈ {`below` (loser anomaly: split mean R below cohort complement), `above`} — both directions are enumerated from one two-sided statistic; the profile classifies by effect sign.
- **Cohort minimums.** A cohort contributes splits only with ≥100 rows; a split is ranked only with ≥30 rows (split count within the cohort). Cohorts/splits below minimum are listed on the profile with counts + reason (never silent, RSI2-16 discipline).
- **Per-split statistics.** `n`, `n_h1`, `n_h2`, `mean_r` (net `outcome_r`), `mean_r_gross`, `median_r`, `effect_r = mean_r(split) − mean_r(complement within cohort)`, `mfe/mae` medians (bound-honest, per B1's exit-bar-inclusive caveat), win/loss counts, `t_stat` (Welch), direction.
- **H1/H2 flag** computed from the split's rows within the halves: `stable` iff sign(mean_r | H1) == sign(mean_r | H2) and both halves have ≥30 rows; else `unstable` / `insufficient-halves`. The flag is recorded on every split record; the intake bar is calibration (§6) per spec text — the stability question is flagged, not silently resolved (§12 Q2).
- **Cohort definition.** B1's TFT header defines cohort = cell. RSI2-5's "≥100/cohort" needs a mining cohort unit; this design makes it **configuration**: default `family-pool` (all admissible rows of one strategy family across its admissible cells, e.g. `dc-rsi` ≈ 4.7k rows) so the real B1 data yields minable cohorts for kz-adx/dc-rsi/sq-vol, while `lbo` (~24 rows pooled) is honestly reported as below-minimum and excluded. `cell` and `symbol` cohort modes also supported for sensitivity. *(Ambiguity Q1 flagged — §12.)*

---

## 6. Null calibration (RSI2-14, mandatory)

Spec verbatim (RSI2-14): "**Mandatory null calibration:** a mined split may enter the backlog only if its permutation null (within its mining batch, ≥1000 permutations or exact where computable) gives family-wise p < 0.05."

- **Batch** = one `mine.py` run over one TFT set (`batch_id` = content hash of {tft header sha256, config, seed, code commit}).
- **Family** = **all splits enumerated in the batch** (all cohorts, all feature groups, both directions). This is the conservative reading of "within its mining batch" — every candidate tested in the run is in the family, so selection over the ranked profile cannot out-run the correction. *(Ambiguity Q6 flagged — §12.)*
- **Test statistic.** Welch-style mean difference `T = mean_r(split) − mean_r(complement)`; permutation null by **relabeling split membership within the cohort** with split sizes fixed (standard exact-under-H₀ exchangeability permutation), recomputing `T` for **every split in the family on the same permutation draw**.
- **Permutations.** Default `n_perm = 10,000` (spec floor 1,000), drawn with stdlib `random.Random(seed)` shuffles — version-stable for NFR-1 byte-identity; seed recorded in the profile header (RSI2-15 manifest discipline).
- **Exact mode.** When the label-assignment space `C(n_cohort, n_split)` ≤ 100,000, the per-split p-value is additionally computed **exactly** by full enumeration and reported alongside (`p_exact`). Family-wise p always comes from the seeded max-T permutations (exact joint max-T enumeration is combinatorially prohibitive for pooled cohorts); spec's "or exact where computable" is honored per-statistic.
- **Family-wise correction.** Free-step **max-|T|**: for each permutation draw, record the family max |T|; split's family-wise p = share of draws whose family max |T| ≥ observed |T|. Gate: `p_familywise < 0.05` strictly.
- **Quarantine.** Splits failing the gate are written to the batch's quarantine list (`profile.quarantined[]` + intake-side record via `ledger_v2.quarantine(tuple, reason, batch_ref)`). RSI2-14: "**Quarantine:** mined tuples that fail calibration are quarantined; re-registration requires recorded new evidence (reask discipline)." Intake refuses a quarantined tuple unless the payload carries a `new_evidence` block (§8).
- **Property tests** (spec §9): "calibration gate rejects planted noise at expected rate" — synthetic TFTs with planted nulls must yield family-wise pass rate ≈ α; planted effects must survive; H1/H2 flag correctness asserted directly.

---

## 7. Output schema A — profile JSON (`ayumi-rsi-profile-v1`)

Written by `profile.write` to `<out_dir>/profile-<batch_id>.json` (+ checksum sidecar, atomic, B1 artifact discipline). Exact shape:

```jsonc
{
  "schema": "ayumi-rsi-profile-v1",
  "batch_id": "<sha256[:16] of {tft_header_sha, config, seed, code_commit}>",
  "created_utc": "<ISO-8601>",            // header only; body is wall-clock-free (NFR-1)
  "code_commit": "<git sha>",
  "tft": {
    "dir": "<path>",
    "header_sha256": "<…>",
    "tft_schema": "tft_trade_v1",
    "built_from_run": "<run_id>",
    "row_count": 8316,
    "cohorts": 8,
    "gate_sources": {"<cell>": "<b0-manifest | cycle-005 precedent …>"}  // from header
  },
  "config": {
    "cohort_mode": "family-pool | cell | symbol",
    "cohort_min_trades": 100,
    "split_min_trades": 30,
    "n_permutations": 10000,
    "exact_max_space": 100000,
    "alpha_familywise": 0.05,
    "seed": 20261124,
    "split_axes": ["session", "day_of_week", "entry_hour", "atr_tercile",
                   "atr_vs_sma20", "spread_percentile", "htf_alignment",
                   "vwap255", "rsi_state", "adx", "streak"]
  },
  "coverage": {                            // RSI2-3: "coverage % published with every mined report"
    "coverage_pct": null,                  // null + basis while B0 is pending; number once B0 lands
    "basis": "b0-pending: cycle-005 anchor precedent only (8 cells)",
    "exactly_replayable": null,
    "enumerated": null
  },
  "feature_coverage_report": {             // RSI2-16: exclusions surfaced, never silent
    "<cohort>": {"excluded": ["spread_percentile"], "coverage": {"spread_percentile": 0.0, "...": 0.0}}
  },
  "discovery_units": [                     // §4: partitions are recorded, not implied
    {"cohort": "dc-rsi", "cells": [{"cell": "dc-rsi@IS", "window": "IS",
      "span": ["<first_entry_ts>", "<last_exit_ts>"], "n": 3476,
      "n_h1": 1738, "n_h2": 1738, "boundary_ts": "<ts>",
      "trades_sha256": "<…>", "gate_source": "<…>"}]}
  ],
  "splits": [
    {
      "split_id": "<sha256[:16] of (cohort, feature_group, value, direction, batch_id)>",
      "cohort": "dc-rsi", "feature_group": "rsi_state", "value": "oversold", "direction": "below",
      "n": 412, "n_h1": 201, "n_h2": 211,
      "mean_r": -0.51, "mean_r_gross": -0.44, "median_r": -0.38,
      "effect_r": -0.19,                    // vs cohort complement
      "win_rate": 0.31, "mfe_r_median": 0.42, "mae_r_median": -0.55,
      "h1_h2_flag": "stable",               // stable | unstable | insufficient-halves
      "h1_mean_r": -0.49, "h2_mean_r": -0.53,
      "t_stat": -3.1, "p_raw": 0.0012, "p_exact": null,
      "p_familywise": 0.004,
      "calibration": "PASS",                // PASS iff p_familywise < 0.05
      "provenance": {                       // RSI2-5: cells, windows, counts, partitions
        "cells": [{"cell": "dc-rsi@IS", "window": "IS", "n": 412, "n_h1": 201, "n_h2": 211}],
        "batch_id": "<…>", "discovery_span_refs": ["dc-rsi@IS"],
        "partition_record_sha256": "<…>"
      }
    }
  ],
  "ranked_losers":  ["<split_id>", "…"],   // calibration-PASS, direction below, sorted by |effect_r| desc, stable first
  "ranked_survivors": ["<split_id>", "…"],
  "anomalies_for_backlog": [               // calibration-PASS only; intake payload seeds (§8)
    {"split_id": "…", "tuple": {"feature_predicates": [{"feature": "rsi_state", "op": "==", "value": "oversold"}],
     "direction": "loser", "population": {"cohort": "dc-rsi", "family": "dc-rsi"}},
     "provenance_ref": "<split_id>"}
  ],
  "quarantined": [                          // RSI2-14 reask discipline
    {"split_id": "…", "tuple_ref": "…", "reason": "familywise p=0.23 >= 0.05", "batch_id": "…"}
  ],
  "below_minimum": [                        // honest reports, never silent
    {"cohort": "lbo", "n": 24, "reason": "cohort < 100 trades — excluded from mining"},
    {"cohort": "sq-vol", "feature_group": "session", "value": "asia", "n": 17,
     "reason": "split < 30 trades — not ranked"}
  ],
  "homogeneous_corpse": null                // §8: when zero splits pass, an honest report object instead:
  // {"verdict": "corpse pile too homogeneous", "n_splits_enumerated": 1184,
  //  "n_passing": 0, "pivot_note": "forward-emitted trades", "coverage_pct": null}
}
```

Notes: `created_utc` lives only in the header and is excluded from the determinism hash; a byte-identical re-run test (spec §9 "Determinism: byte-identical re-run") hashes the body with the header field normalized. The current B1 data will show `spread_percentile` absent from all cohorts' split axes (blocked 0% coverage — postmortem §6) and every cohort's HTF splits carrying the seam-refusal fallback citation via `provenance_notes` — both surface on the profile, no schema change.

---

## 8. Output schema B — backlog v2 intake API + ledger v2 (`ayumi-backlog-hypothesis-v2`)

Spec verbatim (RSI2-6, line 69): "**Backlog v2.** Source classes (MINED/ADVERSARIAL/STYLE-LENS/EXTERNAL/OWNER), tuple-novelty gate, consensus-prior "why here, why now" requirement, diversity quotas (≤30% one source class, ≤30% one factor family, ≤3 shared-factor hypotheses per cycle per RSI2-14). Pre-registration enforced; verdicts write back to findings-ledger v2 schema (source class, novelty id, partition record, conversion links, quarantine refs)."

**Surface.** File-backed, append-only (consistent with the repo's artifact style and the "no live services" research constraint; the Desk UI remains Ava's surface per §6 "Research Desk | Ava | backlog schema extends additively" — intake is the write path the Desk calls). Store: `data/rsi/backlog_v2/hypotheses.jsonl` + index `novelty_index.json` + cycle quota counters. All writes atomic + sidecar (B1 helpers).

**API** (`backlog_intake.py`):

```python
register_hypothesis(payload: BacklogHypothesisV2) -> RegistrationRecord
# validation chain, each step fail-loud, in this order:
#  1 schema            – exact schema string + required fields
#  2 source class      – vocabulary {MINED, ADVERSARIAL, STYLE-LENS, EXTERNAL, OWNER}
#  3 novelty gate      – canonical tuple absent from novelty_index (any status,
#                        including quarantined/refused) else REJECT non-novel
#  4 consensus prior   – non-empty why_here + why_now (+ citations) REQUIRED
#  5 partitions        – discovery refs resolve to registry entries; evaluation
#                        windows disjoint from ALL registry spans (§4); record frozen
#  6 quotas            – cycle-scope counters: ≤30% per source class,
#                        ≤30% per factor family, ≤3 per shared factor family (§12 Q5)
#  7 pre-registration  – population lock, evaluation windows, gates frozen +
#                        hashed (R:R floor hash unchanged per RSI2-7)
#  8 quarantined tuples– refused unless payload.new_evidence present (reask)
# append {record}; update index + quota counters atomically
quarantine(tuple_ref, reason, evidence_ref) -> QuarantineRecord
record_verdict(hypothesis_id, verdict, artifact_refs) -> LedgerV2Record   # via ledger_v2
```

**Payload schema (exact):**

```jsonc
{
  "schema": "ayumi-backlog-hypothesis-v2",
  "proposed_by": "<agent-or-owner id>",
  "cycle_id": "<cycle identifier — quota + scorecard scope, RSI2-9 denominators>",
  "source_class": "MINED",                 // MINED | ADVERSARIAL | STYLE-LENS | EXTERNAL | OWNER
  "tuple": {                               // canonical novelty tuple (§12 Q4)
    "feature_predicates": [{"feature": "rsi_state", "op": "==", "value": "oversold"}],
    "direction": "loser",                  // loser | survivor
    "population": {"family": "dc-rsi", "cohort_mode": "family-pool"}
  },
  "consensus_prior": {                     // RSI2-6 "why here, why now" — required, non-empty
    "why_here": "<mechanism story grounded in cited evidence>",
    "why_now": "<why this cycle — evidence age, regime context>",
    "citations": ["<artifact paths / spec refs>"]
  },
  "partitions": {                          // RSI2-14 three-partition record, immutable after intake
    "discovery": {"span_refs": ["dc-rsi@IS"], "registry_sha256": "…"},
    "registration": {"intake_ts_utc": null, // stamped by intake at append time
                     "frozen_gates": {"rr_floor_hash": "…", "config_hash": "…",
                                      "population_lock": "…"}},
    "evaluation": [{"window": ["<start>", "<end>"], "cells_or_source": "<ref>",
                    "disjointness_proof_ref": "…"}]
  },
  "provenance": {                          // RSI2-5 for MINED; structured refs for other classes
    "mining_batch_id": "…", "split_id": "…", "p_familywise": 0.004,
    "cells_windows_counts": [{"cell": "dc-rsi@IS", "window": "IS", "n": 412}]
  },
  "new_evidence": null,                    // required non-null to re-register a quarantined tuple
  "preregistration": {
    "hypothesis_statement": "<falsifiable statement>",
    "test_plan_ref": "<filter-lab / conversion plan, RSI2-7>",
    "minimum_effect_r": 0.10               // RSI2-7 verbatim floor
  }
}
```

**Registered record (what append produces):** payload + `{"hypothesis_id": "<sha256[:16]>", "intake_ts_utc", "partition_sha256", "novelty_id", "quota_state_at_intake", "status": "registered"}`. Verdict write-back (`ledger_v2.py`) appends a findings-ledger v2 record carrying exactly the RSI2-6-listed fields: source class, novelty id, partition record ref, conversion links (B3 fills), quarantine refs — additive over v1, **retest clock preserved** (§6 ledger row); the v1 ledger's on-disk location is Ava-owned and is a named dependency to confirm at build dispatch (§12 Q8), not guessed.

**Consensus-prior for MINED:** the mining job auto-drafts `why_here` from the anomaly's evidence (effect, cells, H1/H2 stability) and a templated `why_now`; intake enforces presence and non-emptiness; content quality is Desk/owner review — the API validates structure, not prose.

---

## 9. Failure modes & honest reports (each with its detection + behavior)

| # | Failure | Behavior |
|---|---|---|
| 1 | Cohort < 100 trades (e.g. `lbo`, 24 rows pooled) | Excluded from mining; listed on `profile.below_minimum` with counts — never silent (RSI2-16 discipline) |
| 2 | Split < 30 trades | Not ranked; listed with reason |
| 3 | **No calibration-passing split** | Spec §8 verbatim handling: honest "corpse pile too homogeneous" report (`profile.homogeneous_corpse`) with n enumerated/n passing + pivot note to forward-emitted trades. Zero-pass is a valid outcome (§10 A4) — the build must NOT treat it as an error exit |
| 4 | Tuple fails calibration but "looks good" | Quarantine list (profile + ledger); re-registration refused without recorded new evidence (reask discipline, RSI2-14) |
| 5 | Evaluation window overlaps any registry span | Intake refuses, naming the overlapping span and hypothesis (fail-loud); this is the §8 "partition violation → fail-loud" enforced at the earliest possible point |
| 6 | Partition registry entry mutated post-intake | `partition_sha256` mismatch → loud failure; affected hypotheses quarantined pending re-partitioning (§8) |
| 7 | TFT header lacks coverage/exclusions, or wrong schema | `contract.open_tft` raises — inherited fail-loud, no B2 code bypasses |
| 8 | `spread_percentile` blocked (current reality) | Split axis absent per cohort; reported via `feature_coverage_report`; flips to primary/fallback with **no schema change** when the data lane lands (postmortem §6 precedent) |
| 9 | OOS anchor drift rows in the TFT (postmortem §3) | Rows are ingested with their gate sources; profile carries `gate_sources` per cell; B0 will classify these honestly (`approximate`) — mining does not re-litigate classification |
| 10 | Non-deterministic re-run | Guarded by design (§1.4): stdlib PRNG, sorted iteration, `sort_keys`, wall-clock quarantined to header; byte-identity test |
| 11 | H1 backfill volume discrepancy (postmortem §4b) | Mining is downstream: it consumes only contract-verified rows and carries `fallback:htf-h1-from-frozen-csv(seam-refused)` citations verbatim into `provenance`; no new H1 exposure; the data-lane audit finding stays with the orchestrator |
| 12 | Over-quota registration attempt | Refused with the quota report (which gate, current counts); caller re-submits next cycle (§12 Q5) |

---

## 10. Build decomposition (≤3 SP total — three 1-SP cards)

| Card | Scope | Files | Exit proof |
|---|---|---|---|
| **B2-1 (1 SP)** — partitions + mining core | §4 + §5: discovery units, H1/H2, registry (v1 schema), split enumeration, cohort minimums; contract-strict reads | `partitions.py`, `mining.py`, `test_partitions.py`, `test_mining.py` | unit tests incl. partition-immutability mutation-attempt test (§9 list); mining-consumer conformance test added to the B1 consumer-gate family |
| **B2-2 (1 SP)** — calibration + profile | §6 + §7: permutation/exact null, family-wise max-T, `ayumi-rsi-profile-v1` writer, honest reports, coverage % plumbing | `calibration.py`, `profile.py`, `mine.py`, `test_calibration.py`, `test_profile.py` | property tests: planted noise rejected at expected rate, planted effect survives, H1/H2 flag correctness; byte-identical re-run; real-data smoke on the B1 8,316-row TFT sample |
| **B2-3 (1 SP)** — intake + ledger v2 | §8: validation chain, novelty gate, quotas, pre-registration freeze, quarantine/reask, verdict write-back; end-to-end TFT → profile → intake | `backlog_intake.py`, `ledger_v2.py`, `test_backlog_intake.py`, `test_ledger_v2.py` | e2e on the real sample incl. quota + novelty refusals; additive-v2 + retest-clock tests |

Order 1→2→3 (each depends on the previous); cards 1–2 are independent of the Desk (pure artifacts), card 3 is the only piece that must be coordinated with Ava's Desk/ledger surfaces. Total ≤3 SP — matches spec §7's "Sizing ~20–26 SP post-revision → decompose to ≤3 SP cards" discipline.

---

## 11. Test strategy mapping (spec §9 → B2 tests)

| Spec §9 item | B2 test |
|---|---|
| novelty-gate tuple logic | `test_backlog_intake.py` — exact-tuple, canonicalization, quarantined-tuple reask |
| partition immutability (mutation attempt fails) | `test_partitions.py` + registry hash test |
| provenance-flag rules | inherited via `contract.iter_rows` (conformance test for the mining consumer) |
| Statistical: calibration rejects planted noise at expected rate | `test_calibration.py` property tests (seeded) |
| Statistical: H1/H2 flag correctness | `test_mining.py` boundary + agreement cases |
| Determinism byte-identical re-run | `test_profile.py` |
| Integration: replay → manifest verify → TFT → calibrated profile with coverage % | B2-2 real-data smoke (B1 artifacts already end-to-end through TFT) |

---

## 12. Spec ambiguities FLAGGED to Ava (design does not silently resolve these)

| # | Ambiguity | Design default (implemented unless overruled) |
|---|---|---|
| Q1 | RSI2-5's "≥100/cohort" does not define the cohort **unit**; B1's header fixes cohort = cell for coverage, but several real cells are far below 100 trades (lbo = 22/2) | Cohort unit is config; default `family-pool` |
| Q2 | Spec bars intake only on calibration failure; unclear whether an **H1/H2-unstable** but calibration-passing split may be registered | Unstable splits are ranked + flagged but NOT pushed to `anomalies_for_backlog` (conservative); single-constant override if Ava rules otherwise |
| Q3 | Evaluation windows: pre-B0, which holdouts are legitimate, and may B0-`approximate` cells serve as evaluation partitions later? (Interacts with the postmortem OOS-drift finding) | Intake refuses unprovable disjointness; evaluation sourcing policy deferred to Ava/B0 |
| Q4 | "Tuple-novelty gate" does not define tuple **canonicalization** | Canonical tuple = sorted feature predicates + direction + population; any prior registration (incl. quarantined/refused) blocks |
| Q5 | Do over-quota registrations **refuse** or **queue** for the next cycle? | Refuse with explicit quota report |
| Q6 | "family-wise p … within its mining batch": is the family all splits in the run, or per-cohort/per-feature sub-families? | Whole-batch family (most conservative; matches the anti-multiplicity intent) |
| Q7 | `entry_hour` splitting: 24 raw values inflate the test family | Enumerate as-is (no discretionary binning); correction absorbs the cost |
| Q8 | Findings-ledger **v1 location + additive v2 mechanics** (Ava-owned per §6) | Build dispatch must supply the v1 path; `ledger_v2` additive + retest-clock-preserved tests are written against fixtures until then |

Also noted (not ambiguities): the B1 postmortem's H1-volume data-lane finding and the OOS anchor drift decision ("re-record vs hold for B0") remain **orchestrator-owned**; B2 consumes whatever TFT passes the contract and reports gate sources honestly.

---

## Appendix A — verbatim spec excerpts (docs/specs/ayumi-rsi-cycle-v2-1.1.0.md)

**RSI2-14 (line 56):** "**Temporal firewall.** Every hypothesis records three partitions at intake: (a) **discovery window** — data the anomaly was mined/selected on; (b) **registration** — intake timestamp + frozen gates; (c) **evaluation windows** — untouched fresh holdouts never used in any prior mining, selection, or filter-ranking step. Greedy filter selection (RSI2-7) ranks on the discovery partition ONLY; conversion verdicts read the evaluation partition ONLY. Partition assignments are immutable per hypothesis. **Mandatory null calibration:** a mined split may enter the backlog only if its permutation null (within its mining batch, ≥1000 permutations or exact where computable) gives family-wise p < 0.05. **H1/H2 defined:** chronological halves of the discovery window; a split is H1/H2-stable only if direction agrees in both halves. **Replication gate:** no finding reaches STABLE-CONFIRMED without replication in ≥1 independent cell (different symbol or non-overlapping window). **Correlation cap:** ≤3 hypotheses per cycle may share any factor family (extends the 30% source quota). **Quarantine:** mined tuples that fail calibration are quarantined; re-registration requires recorded new evidence (reask discipline)."

**RSI2-5 (line 68):** "**Mining job.** Aggregate TFT outcomes by feature splits; minimum cohort ≥30 trades/split, ≥100/cohort; H1/H2 flag per RSI2-14 definition; null calibration mandatory per RSI2-14. Output: ranked loser/survivor profile + calibration-passing anomalies pushed to the backlog **with provenance** (cells, windows, counts, partitions). Mining is hypothesis-generation only."

**RSI2-6 (line 69):** "**Backlog v2.** Source classes (MINED/ADVERSARIAL/STYLE-LENS/EXTERNAL/OWNER), tuple-novelty gate, consensus-prior "why here, why now" requirement, diversity quotas (≤30% one source class, ≤30% one factor family, ≤3 shared-factor hypotheses per cycle per RSI2-14). Pre-registration enforced; verdicts write back to findings-ledger v2 schema (source class, novelty id, partition record, conversion links, quarantine refs)."

Supporting, quoted in context above: RSI2-3 ("coverage % published with every mined report"), RSI2-4 (versioned contract + consumer-compatibility exit gate), RSI2-16 (missingness policy, <80% exclusion), §6 interface table rows (Research Desk / findings ledger), §8 failure rows (homogeneous corpse; partition violation; quarantine), §9 test items, §10 A4 ("zero-pass is a valid honest outcome").

## Appendix B — verification performed

- Spec confirmed committed: `git log` shows `850def7f` (spec of record) and `bfe84e23` (readiness 1.1.0 artifact); HEAD `43a2ae4b` merges B1a. Working tree: only untracked data dirs; no B2 code exists (design is pre-build, as intended).
- B1 postmortem located at the workspace mirror (path discrepancy recorded in §0); the 8,316-row/8-cohort real-TFT facts, blocked `spread_percentile`, H1 seam fallback citation, and OOS anchor-drift finding are incorporated (§9 rows 8, 9, 11).
- All four B1 surfaces read in full (`contract.py` 182 L, `tft.py` 182 L, `b0_gate.py` 193 L, postmortem 102 L); `features.py` read for the key vocabularies only.
- No code changed anywhere; no services started; no external messages. Evidence dir contains this design, `spec-excerpts.md`, and `README-sources.md`.
