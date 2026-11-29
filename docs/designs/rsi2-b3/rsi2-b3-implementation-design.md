# RSI v2 B3 — Filter Lab + Conversion Tracking: Implementation Design

**Card:** 41ca0648-e82b-4756-9b0e-7864a9ecac4f (design half of slice B3; Tsubaki builds, Satsuki designed; build card 0be893a9-c268-40ca-be12-e98494a87ddd queued behind this design's approval)
**Designer:** Satsuki (research lane) · 2026-11-24 · Spec of record: `docs/specs/ayumi-rsi-cycle-v2-1.1.0.md` (159 L; unchanged since `850def7f`/`bfe84e23`; repo HEAD now `b6577d1d` — 5 live-emission/docs commits past the task envelope's `3be77b53`, **no `docs/specs/` or `scripts/rsi_v2/` file changed in between**, verified by `git diff --stat 3be77b53..HEAD`)
**Status:** DESIGN — awaiting orchestrator (Ava) review. Read-only research; no code was changed. All spec quotations are verbatim (line numbers from the committed file).

---

## 0. Sources read (verified before designing)

| Source | Where | Note |
|---|---|---|
| Spec §1 S2, §3 RSI2-7/14 (plus RSI2-4/5/6/9/13/16, §2, §5, §8, §9, §10 A5) | `docs/specs/ayumi-rsi-cycle-v2-1.1.0.md` (159 L) | verbatim excerpts in `spec-excerpts.md`; key lines: RSI2-7 @ L70, RSI2-14 @ L56, S2 @ L35 |
| `scripts/rsi_v2/contract.py` (182 L) | Ayumi repo, main | `open_tft`/`iter_rows`/`cohort_coverage`/`excluded_features`, `REQUIRED_TRADE_FIELDS`, `COVERAGE_FLOOR=0.80`, `TftContractError` — the B3 consumer interface |
| `scripts/rsi_v2/partitions.py` (300 L, B2-landed) | Ayumi repo, main | registry `ayumi-partition-registry-v1`, `record_discovery` (hash-immutability), `verify_registry`, `all_spans`, `evaluation_conflicts`, `check_evaluation_source` (Q3 ruling encoded), `PartitionError` |
| `scripts/rsi_v2/backlog_intake.py` (366 L, B2-landed) | Ayumi repo, main | 8-step chain; `canonical_tuple` (Q4), `MINIMUM_EFFECT_R_FLOOR=0.10`, frozen gates `{rr_floor_hash, config_hash, population_lock}`, `load_hypotheses` (B3's input reader), `IntakeError` |
| `scripts/rsi_v2/ledger_v2.py` (160 L, B2-landed) | Ayumi repo, main | `record_verdict(..., conversion_links=...)` — REQUIRED_V2_FIELDS includes `conversion_links` ("B3 fills"); retest clock preserved; `LedgerError` |
| `scripts/rsi_v2/mining.py` / `features.py` (axes only) | Ayumi repo, main | `AXIS_VALUE_FIELD` (11 split axes → feature fields) — B3's predicate vocabulary inherits it verbatim |
| `scripts/rsi_cycle_runner_stageb.py` L119–159 | Ayumi repo, main | `_rr_floor_anchor()` — the Owner-owned R:R floor (1.5) version-hash anchored to its source line; **this is the "R:R floor hash"** the conversion clause C5 compares (`replay.py` L217 already imports it — precedent) |
| First mining run report | `data/reports/rsi2-first-mining-run-2026-11-24.md` (18 L) | batch `aad7e665d4fbd65c`: 300 splits, 2 calibration-PASS (sq-vol entry_hour=2, H1/H2 `insufficient-halves`) → **0 backlog intake** (Q2 ruling); registry at `data/rsi/partition_registry.json` carries the 300 immutable discovery spans |
| B2 exemplar | `docs/designs/rsi2-b2/rsi2-b2-implementation-design.md` (`b36dac46`) + card cbb10b9a rulings | structure followed; **Q3 ruling reused verbatim** as the evaluation-source policy (already encoded in `partitions.check_evaluation_source`) |

---

## 1. Scope and design principles

B3 = two deliverables from one design: **(1) the filter lab** (RSI2-7 first half) — composable REMOVE-ONLY predicates over the TFT, greedy forward selection on the discovery partition ONLY, depth ≤3, every intermediate stack emitted with its own population + metrics; and **(2) conversion tracking** (RSI2-7 tightened definition) — paired same-cell OOS evaluation of the best stack per hypothesis under six explicit, unit-testable clauses, an eligibility population locked at cycle start, and an **all-attempts conversion ledger** as the durable artifact feeding the RSI2-9 mortality denominator.

Load-bearing principles (each traceable to spec text):

1. **Pre-registration is the entry ticket.** The lab consumes ONLY hypotheses registered through `backlog_intake.register_hypothesis` (read via the public `load_hypotheses`). Ranked-but-not-intaken candidates (today: the sq-vol 02:00 lead, H1/H2 `insufficient-halves`, 0 intake per the Q2 ruling) are **not** lab inputs — otherwise the lab would become a side door around enforced pre-registration. *(Ambiguity Q6 flagged — §13.)*
2. **Contract-strict reads (RSI2-4 both-consumer gate).** RSI2-4: "**Contract versioned (`tft_trade_v1`); consumer-compatibility tests for both consumers (mining job, filter lab) are a B1 exit gate.**" `tests/unit/rsi_v2/test_contract_mining_consumer.py` exists; **the filter-lab half does not yet exist** — B3 adds `test_contract_filterlab_consumer.py` (a NEW file; `contract.py` itself is untouched). All TFT reads go through `open_tft` → `iter_rows`, with `cohort_coverage`/`excluded_features` consulted per cohort before any predicate uses a cohort (conforming-consumer duty).
3. **Remove-only is structural, not convention.** RSI2-7: "Composable remove-only predicates"; §5 rationale: "Filters-remove-only keeps composition from becoming hidden optimization"; §2 (L47): "No parameter re-tuning inside filter composition." The composition runner asserts the invariant (kept = before − removed, kept ⊆ before) on every evaluation and raises `CompositionError` on any future predicate type that could violate it.
4. **Fail-loud everywhere** (RSI2-13, L76: "Fail-loud over silent fallback in all new paths."). Partition violations, lock violations, floor drift: HALT class, cycle block, defect card — §8 (L136): "**Partition violation detected (evaluation window touched by discovery tooling):** fail-loud cycle block, defect card, affected hypotheses quarantined pending re-partitioning." Clause failures (thin population, small Δ) are NOT errors — they are **recorded mortality rows** (RSI2-7: "ALL attempted conversions are reported including failures (mortality denominator)").
5. **Firewall asymmetry.** Selection ranks on the discovery partition ONLY; conversion reads the evaluation partition ONLY (RSI2-14, L56). The two code paths are separate modules (`filterlab` vs `conversion`); each asserts its partition before reading, and neither can reach the other's rows (structural test on the call graph).
6. **Determinism** (NFR-1): identical inputs+envs → byte-identical ledger/stack-record **bodies**; wall-clock (`attempted_at_utc`, `locked_at_utc`) lives in header-only fields excluded from the determinism digest, mirroring the B2 profile convention. Sorted iteration everywhere; `artifacts.write_json_atomic`/`write_atomic` + checksum sidecars (B1 helpers).
7. **All-attempts honesty, including empty cycles.** With today's zero-intake backlog the first real B3 run has zero eligible hypotheses: the run emits an honest `no_eligible_hypotheses` report and mortality `0 attempts / 0 converted` — a valid outcome (§10 A4 discipline: "zero-pass is a valid honest outcome"; §8 homogeneous-corpse analog). The ledger is the record of ATTEMPTS, and attempt-less cycles are reported, never fabricated.

---

## 2. Module layout (what Tsubaki adds)

All new modules live beside the B1/B2 surfaces in `scripts/rsi_v2/`. **No B1 or B2 file is modified** — the only repo-surface additions beside new modules are new test files (including the missing RSI2-4 filter-lab consumer gate). Dependency direction is acyclic:

```
scripts/rsi_v2/
  filterlab.py          # predicate vocabulary (11 axes), remove-only composition,
                        #   depth<=3, greedy forward selection (discovery ONLY),
                        #   inert-stack detection, intermediate-stack records
  eligibility.py        # cycle-start population lock (ayumi-eligibility-lock-v1),
                        #   lock verify/re-derive, EligibilityLockError
  conversion.py         # paired same-cell evaluation on the EVALUATION partition,
                        #   six clauses (C1..C6), verdict classification
  conversion_ledger.py  # all-attempts ledger rows (append-only jsonl + sidecar),
                        #   mortality tally, ledger_v2.record_verdict bridge
  convert.py            # thin CLI: lock -> select -> attempt -> ledger -> write-back
tests/unit/rsi_v2/
  test_filterlab.py               # remove-only invariant, depth cap, greedy determinism,
                                  #   inert reporting, selection-span HALT
  test_eligibility.py             # lock freeze, mid-cycle mutation, lock-artifact mutation
  test_conversion.py              # clause boundaries (delta=0.10 inclusive, n=29/30,
                                  #   flip sign), evaluation-overlap HALT
  test_conversion_ledger.py       # all-attempts completeness, mortality tally,
                                  #   ledger_v2 bridge (conversion_links), byte-identical body
  test_contract_filterlab_consumer.py  # RSI2-4 second-consumer gate (joins
                                       # test_contract_mining_consumer.py; new file)
```

Import rule: `filterlab` ← (`contract`, `partitions`, `features.AXIS...`/`PROVENANCE_KEYS`, `mining.AXIS_VALUE_FIELD`); `eligibility` ← (`contract`, `partitions`, `artifacts`, runner `stageb._rr_floor_anchor` — same import `replay.py` already uses); `conversion` ← (`filterlab` stacks as data, `eligibility`, `partitions`); `conversion_ledger` ← (`conversion`, `ledger_v2`, `artifacts`); hypotheses read only via `backlog_intake.load_hypotheses` (public reader). Nothing imports `profile` or `mine`. Estimated sizes: filterlab ~350 LOC, eligibility ~220, conversion ~280, conversion_ledger ~180, convert.py ~120 — inside the ≤3 SP decomposition (§12).

---

## 3. Data flows

```mermaid
flowchart TD
  H[backlog_v2/hypotheses.jsonl\nregistered v2 records ONLY] -->|load_hypotheses| LOCK[eligibility.py:\ncycle-start lock\nayumi-eligibility-lock-v1]
  TFT[tft_trade_v1\ntft dir] -->|contract.open_tft / iter_rows\ncoverage consulted per cohort\nno schema bypass| LOCK
  LOCK -->|population frozen:\nper-cell membership digests\npopulation_sha256| FL[filterlab.py:\npredicate stacks,\ngreedy forward selection]
  REG[data/rsi/partition_registry.json\nB2 discovery spans, immutable] -.selection rows MUST lie inside\nregistered discovery spans\nper-cell check.-> FL
  FL -->|ayumi-filter-stack-v1\nEVERY intermediate stack\nwith own population + metrics| CV[conversion.py:\npaired same-cell,\nclauses C1..C6]
  LOCK -->|eligibility population| CV
  REG -.evaluation_conflicts == empty\nRE-checked at attempt time.-> CV
  FLOOR[stageb._rr_floor_anchor\nOwner-owned R:R floor hash] -.C5 floors intact.-> CV
  CV -->|CONVERTED / NOT-CONVERTED /\nINERT / HALT| LED[conversion_ledger.py:\nall-attempts jsonl\n+ mortality tally]
  LED -->|record_verdict\nconversion_links=[row ids]| LV2[ledger_v2.py:\nfindings-ledger v2\nretest clock preserved]
  LED -.conversions + mortality\nRSI2-9 denominators.-> SC[scorecard refs\nB5 consumes]
```

Step narrative:

1. **Lock (cycle start).** `convert.py` loads registered hypotheses for `--cycle-id`, opens the TFT via `contract.open_tft`, and for each hypothesis builds its eligibility population (evaluation-source cells ∩ hypothesis population family), then writes one `ayumi-eligibility-lock-v1` record (§6): per-cell membership digests, registry file hash at lock, `rr_floor_hash`, `population_sha256`. Locking happens BEFORE any selection runs — mid-cycle mutation later fails loud, never re-baselines.
2. **Select (discovery ONLY).** For each locked hypothesis, `filterlab.select_stack` reads ONLY rows inside the hypothesis's registered discovery spans (per-cell span check; a row outside any span → `SelectionPartitionError` → HALT). Greedy forward selection (§4) evaluates every candidate stack at every depth step; **every intermediate stack — winners and losers — is emitted** as an `ayumi-filter-stack-v1` record with its own population + metrics (RSI2-7: "every intermediate logged").
3. **Attempt (evaluation ONLY).** The best non-inert stack per hypothesis enters `conversion.evaluate`: re-derive the eligibility population from the CURRENT contract-verified rows and compare against the lock (C6); re-check `evaluation_conflicts` against the (possibly grown) registry; read evaluation rows; run the paired same-cell comparison and clauses C1–C5 (§7).
4. **Ledger (all attempts).** Every attempt — CONVERTED, NOT-CONVERTED (with per-clause detail), INERT, HALT — appends one `ayumi-conversion-ledger-row-v1` record (§9) to the append-only cycle ledger. Nothing is dropped (red-side proof §11).
5. **Write-back.** Each completed (non-HALT) attempt writes back via `ledger_v2.record_verdict(hypothesis_id, verdict, ..., conversion_links=[ledger_row_id])` — the field B2 reserved ("B3 fills"). HALT rows also write back (verdict `HALTED`) — a halt is information, not silence.
6. **Scorecard refs.** `conversion_ledger.mortality_tally` emits the RSI2-9 inputs: `attempts`, `converted`, `mortality = 1 − converted/attempts`, inert count, per-clause failure histogram — B5 consumes these refs; the ledger is the single denominator source.
7. **Honest empty cycle.** Zero registered hypotheses → run report `{"no_eligible_hypotheses": true, "attempts": 0, ...}` (valid outcome; §1.7). No fabrication, no silent success.

---

## 4. Filter-lab core: predicates, composition, greedy selection (RSI2-7)

Spec verbatim (RSI2-7, L70): "**Filter lab (conversion definition tightened v1.1.0).** Composable remove-only predicates over the TFT; greedy forward selection on the discovery partition; depth ≤3; every intermediate logged."

- **Predicate** = `(feature_axis, op, value)` where `feature_axis` ∈ the 11 `PROVENANCE_KEYS` groups (inherited from `mining.AXIS_VALUE_FIELD`: session, day_of_week, entry_hour, atr_tercile, atr_vs_sma20, spread_percentile, htf_alignment, vwap255, rsi_state, adx, streak) and `op` ∈ `{"==", "!="}` (`!=` = "remove everything except `value`" — both ops remove-only). Per-cohort admissibility: an axis excluded by the header for any contributing cell (`excluded_features`, <80% coverage) contributes no predicates there — RSI2-16 conforming-consumer duty, consulted BEFORE candidate enumeration. Today that means `spread_percentile` predicates cannot exist (blocked 0%); when the data lane lands they appear with **no schema change**. *(Op-vocabulary ambiguity Q4 flagged — §13.)*
- **Candidate universe** = the categorical values OBSERVED in the hypothesis's discovery population per admissible axis (enumerated from the rows; no discretionary binning — same posture as the Q7 ruling for mining). For a loser-hypothesis tuple, the mined split's own predicate is always included as a depth-1 candidate (the lab must at least test the registered anomaly itself).
- **Stack** = a set of ≤3 predicates (stored sorted for canonical hashing; lineage via `parent_stack_id`). **Depth = predicate count ≤ 3.** *(Depth-semantics ambiguity Q10 flagged — §13.)*
- **Remove-only invariant (structural):** `kept = before − ⋃ matches(predicates)` (for `direction=loser`; survivor stacks remove the complement — *(flagged Q10)*), asserted on every evaluation: `kept ⊆ before` and `|kept| == |before| − |removed|`. Violation → `CompositionError` (spec §9 L141 unit item: "remove-only invariant").
- **Stack metrics (discovery partition only):** `n_before`, `n_removed`, `n_kept`, `mean_r_before`, `mean_r_kept` (net `outcome_r`; gross reported alongside — *(expectancy-definition ambiguity Q1 flagged — §13)*), `expectancy_delta = mean_r_kept − mean_r_before`, per-cell breakdown, H1/H2 flag of the kept population (disclosed, not gated — Q2-ruling posture).
- **Greedy forward selection:** start from the empty stack; at each step d = 1..3 evaluate ALL candidate extensions on the discovery partition; objective = `expectancy_delta`, maximize; tie-breaks: (1) larger `n_kept`, (2) lexicographically smallest canonical stack id — fully deterministic. Winner becomes the current stack; **every candidate evaluated at every step is recorded** (winners AND losers — "every intermediate logged" is read as every evaluated stack). Stop at depth 3 or at a greedy plateau (no candidate beats the incumbent).
- **Selection-side floor:** a candidate with `n_kept < 30` on discovery is recorded (status `below-selection-minimum`) but ineligible to win — greedy cannot chase vanishing populations. 30 is inherited from the B2 `split_min_trades` constant; the evaluation-side gate remains C4. *(Selection-objective + floor ambiguity Q5 flagged — §13.)*
- **Inert stacks:** `n_removed == 0` or `|delta| < 1e-12` → `inert: true` on the stack record, a loud run-report entry, and an `INERT` ledger row WITHOUT an evaluation read (the comparison is definitionally Δ=0; burning evaluation reads on a guaranteed no-op adds nothing the report doesn't already say). Inert stacks count in the mortality denominator. *(Ambiguity Q8 flagged — §13.)*

---

## 5. Partition discipline (RSI2-14 + Q3 ruling) — selection AND conversion sides

Spec verbatim (RSI2-14, L56): "**Temporal firewall.** … (c) **evaluation windows** — untouched fresh holdouts never used in any prior mining, selection, or filter-ranking step. Greedy filter selection (RSI2-7) ranks on the discovery partition ONLY; conversion verdicts read the evaluation partition ONLY. Partition assignments are immutable per hypothesis."

**Selection side (filter lab = "filter-ranking step"):**

- Selection rows are bounded by the hypothesis's REGISTERED discovery spans — the B2 registry (`data/rsi/partition_registry.json`, 300 immutable spans from batch `aad7e665d4fbd65c`) already records every mining span at cohort and per-cell granularity. The lab appends **nothing** to the registry: selection reuses the hypothesis's own discovery partition (RSI2-14: discovery window = "data the anomaly was mined/selected on" — mining and selection share it). The hypothesis's `partitions.discovery.span_refs` MUST resolve to registry records at lock time; unresolved → lock refusal.
- **Per-cell span check:** a selection row qualifies only if its `cell_id` is one of the span's cells AND its `entry_ts` lies within that cell's recorded span. Any row outside → `SelectionPartitionError` → **per-cell HALT → cycle block** (§8 L136 fail-loud behavior; defect card; affected hypotheses quarantined pending re-partitioning). *(Cell-level vs cohort-level span boundary — flagged Q9's sibling, stated as default: cell-level, the conservative intersection.)*
- Structural asymmetry: `filterlab` and `conversion` never share a row-fetching code path; each asserts its partition before reading (§1.5). The unit test asserts the call graph (`conversion` cannot import `filterlab`'s selection reader).

**Conversion side (evaluation):**

- Evaluation sources per the **Q3 ruling on card cbb10b9a** (verbatim from the ruling): "evaluation partitions = (a) exactly-replayable B0 cells NOT used in discovery, plus (b) fresh live-emitted trades (B1a) as they accumulate — live trades are the cleanest untouched holdouts; B0-approximate cells may NEVER serve as evaluation (unprovable disjointness)." This is already encoded in `partitions.check_evaluation_source` (`EVAL_SOURCE_CLASSES = ("b0-exactly-replayable", "live-emitted")`); B3 passes every evaluation source through it — approximate is refused loudly at lock time.
- **Disjointness is re-checked at attempt time, not just lock time.** The registry can grow mid-cycle (another mining batch). Before reading any evaluation row, `evaluation_conflicts(registry, window)` must be empty — a new span overlapping our evaluation window is a partition violation → per-cell HALT → cycle block (§8 L136), with the overlapping span named.
- **Live accumulation semantics (default, flagged Q9):** live-emitted trades arriving AFTER the cycle-start lock are excluded from this cycle's evaluation population — they are next cycle's holdout growth. The lock freezes the cycle's snapshot; accumulation happens across cycles, which keeps "locked at cycle start" and "as they accumulate" simultaneously true and testable.

---

## 6. The eligibility-lock mechanism (how locked, how enforced, what a violation raises)

Spec verbatim (RSI2-7, L70): "… on an eligibility population locked at cycle start." / S2 (L35): "eligibility population locked at cycle start".

**What is locked:** the *eligibility population* = the paired comparison's BEFORE side — the evaluation-partition trades eligible for a hypothesis's conversion test: cells from the hypothesis's evaluation sources ∩ its population family, frozen at cycle start. The AFTER side is derived at attempt time by remove-only composition and is therefore structurally contained in the locked before-population — gerrymandering the denominator mid-cycle is impossible by construction.

**How locked (creation, cycle start):**

1. Enumerate the population from contract-verified rows; group per cell; for each cell record `n`, `trade_ids_sha256` (hash of the sorted id list) and `outcomes_sha256` (hash of the sorted `(trade_id, outcome_r, exit_ts)` tuples — identity AND outcome, so a mutated outcome breaks the lock even if membership doesn't).
2. Record context: `registry_sha256_at_lock` (file hash of the partition registry), `rr_floor_hash` (via `stageb._rr_floor_anchor()`), `code_commit`, evaluation sources with their `source_class` (Q3-checked) and windows, population definition (family/cohort_mode).
3. `population_sha256` = content hash over the whole member block + definition.
4. Write `ayumi-eligibility-lock-v1` atomically + sidecar into the cycle workspace (`<out_dir>/locks/<cycle_id>/<hypothesis_id>.json`), **append-only**: a second lock for the same `(cycle_id, hypothesis_id)` raises `EligibilityLockError` (re-lock is re-baselining by another name; the cycle must be restarted under a new cycle_id or fixed).

**How enforced (attempt time, per attempt):**

1. Re-read the SAME rows through `contract.iter_rows`; recompute per-cell digests + `population_sha256`; compare against the lock. Any difference — a live trade arriving mid-cycle, a removed trade, a mutated `outcome_r`, a changed cell set, changed coverage — fails.
2. Re-verify the lock artifact's own content hash at load (a tampered/edited lock file fails loud, same pattern as `partitions.verify_registry`).
3. Re-check `evaluation_conflicts` against the current registry (§5).

**What a violation raises:** `EligibilityLockError(RuntimeError)` naming the hypothesis, the offending cell(s), the expected vs observed digests, and the phase (`re-derive` | `lock-artifact` | `registry-growth`). Behavior: HALT class → per-cell quarantine + **cycle block** + defect card (§8 discipline); the ledger records a `HALT` row (so the attempt is visible); affected hypotheses are quarantined pending re-partitioning. There is NO code path that silently rebuilds a population and proceeds.

Exact lock schema:

```jsonc
// <out_dir>/locks/<cycle_id>/<hypothesis_id>.json — ayumi-eligibility-lock-v1
{
  "schema": "ayumi-eligibility-lock-v1",
  "cycle_id": "2026-11-25",
  "hypothesis_id": "<sha256[:16]>",
  "locked_at_utc": "<ISO-8601>",            // header-only (excluded from determinism digest)
  "code_commit": "<git sha>",
  "population": {"family": "sq-vol", "cohort_mode": "family-pool"},
  "evaluation_sources": [
    {"source_class": "live-emitted",        // b0-exactly-replayable | live-emitted (Q3)
     "window": ["<start>", "<end>"], "cells": ["sq-vol@live-…"], "n": 214}
  ],
  "registry_sha256_at_lock": "<file hash>",
  "rr_floor_hash": "<stageb._rr_floor_anchor() hash>",
  "members": {
    "<cell>": {"n": 214,
               "trade_ids_sha256": "<sha256 of sorted ids>",
               "outcomes_sha256": "<sha256 of sorted (id, outcome_r, exit_ts)>"}
  },
  "population_sha256": "<content hash over members + definition>",
  "status": "locked"                         // append-only; never rewritten
}
```

---

## 7. Conversion evaluation: the six clauses (each explicit + unit-testable)

Spec verbatim (RSI2-7, L70): "**A conversion = paired same-cell comparison where OOS expectancy on the evaluation partition flips negative→positive with Δ ≥ +0.10R, floors intact (R:R floor hash unchanged), ≥30 OOS trades, on an eligibility population locked at cycle start.**"

| Clause | Statement (testable form) | Fail behavior |
|---|---|---|
| **C1 paired same-cell** | `cell_set(after) == cell_set(before) == lock.cells` AND `after_ids ⊆ before_ids` (same cells, same windows; remove-only subset) | NOT-CONVERTED (`unpaired`) — structural violation should be impossible (invariant); if raised it is a defect |
| **C2 flip negative→positive** | `mean_r(before) < 0` AND `mean_r(after) > 0` (strict inequalities; boundary cases are NOT-CONVERTED) | NOT-CONVERTED (`no-flip`) with both means recorded |
| **C3 minimum effect** | `delta = mean_r(after) − mean_r(before) ≥ +0.10R` (inclusive at exactly +0.10R; constant reused from `backlog_intake.MINIMUM_EFFECT_R_FLOOR`) | NOT-CONVERTED (`delta < floor`) with delta recorded (§9 L144: "conversion minimum-effect boundary") |
| **C4 ≥30 OOS trades** | `n_after ≥ 30` (the filtered population is the claim's denominator — default, flagged Q3). `n_before < 30` → NOT-CONVERTED (`thin-baseline`) regardless of delta | NOT-CONVERTED (`below-minimum`) |
| **C5 floors intact** | `stageb._rr_floor_anchor()` hash at attempt == the hypothesis's registered `frozen_gates.rr_floor_hash` (intake step 7 froze it) | **HALT + defect** (default, flagged Q7): floor drift is Owner-owned config change mid-cycle — it invalidates every conversion in flight, not just this one |
| **C6 eligibility locked** | lock verified per §6 (re-derived digests equal; lock artifact hash ok; registry-growth check clean) | **HALT** (`EligibilityLockError`) — never a mortality row: a broken lock invalidates the comparison's base, not its result |

**Verdict classification:** `CONVERTED` iff C1–C6 all PASS; `NOT-CONVERTED` (with per-clause PASS/FAIL detail) for clause failures; `INERT` for discovery-inert stacks (§4 — no evaluation read); `HALT` for C5/C6/partition violations → cycle block, defect card, quarantine pending re-partitioning. Every verdict lands in the ledger (§9); mortality = `NOT-CONVERTED + INERT + CONVERTED` attempts with `converted/attempts` reported (RSI2-9: "conversions + mortality (RSI2-7 all-attempts)").

Paired-comparison mechanics: before = the locked eligibility population restricted to the attempt's evaluation windows; after = rows remaining after the stack's removal over that same row set. Expectancy = mean net `outcome_r` (gross alongside — Q1). H1/H2 flags of both sides disclosed in the row (not gated — halves on OOS evaluation are a diagnostic, not a firewall element).

---

## 8. Output schema A — intermediate stack records (`ayumi-filter-stack-v1`)

One record per candidate stack evaluated at any depth step (winners and losers), written to `<out_dir>/stacks/<cycle_id>/<hypothesis_id>/stack-<stack_id>.json` (and embedded in the run summary). Exact shape:

```jsonc
{
  "schema": "ayumi-filter-stack-v1",
  "stack_id": "<sha256[:16] of sorted predicates + hypothesis_id + run_id>",
  "hypothesis_id": "<…>", "cycle_id": "<…>", "run_id": "<…>",
  "code_commit": "<…>",
  "depth": 2,                               // predicate count, <=3
  "direction": "loser",                     // loser | survivor (removal semantics §4)
  "predicates": [
    {"feature": "entry_hour", "op": "==", "value": 2},
    {"feature": "htf_alignment", "op": "!=", "value": "aligned"}
  ],
  "parent_stack_id": "<…> | null",          // greedy lineage
  "selection": {
    "partition": "discovery",               // asserted; never "evaluation"
    "span_refs": ["sq-vol"],                // registered discovery span refs
    "n_before": 3000, "n_removed": 287, "n_kept": 2713,
    "mean_r_before": -0.21, "mean_r_kept": -0.14,
    "expectancy_delta": 0.07,
    "mean_r_gross_kept": -0.06,             // reported alongside (Q1)
    "h1_h2_flag": "stable",                 // stable | unstable | insufficient-halves (disclosed)
    "inert": false,
    "status": "evaluated",                  // evaluated | below-selection-minimum | winner-at-step-d
    "greedy": {"step": 2, "candidates_evaluated": 47, "objective_rank": 1,
               "tie_break": "n_kept desc, stack_id asc"}
  },
  "per_cell": [
    {"cell": "sq-vol@IS", "n_before": 1900, "n_removed": 190, "n_kept": 1710,
     "mean_r_before": -0.24, "mean_r_kept": -0.15}
  ],
  "admissibility": {                        // RSI2-16: per-cohort exclusions consulted
    "excluded_axes": ["spread_percentile"],
    "candidate_axes_available": ["session", "day_of_week", "entry_hour", "..."]
  }
}
```

Every intermediate stack is emitted — a depth-3 run over ~47 candidates yields 47 depth-1 records + ~46 depth-2 + the depth-3 step's records. Determinism: the stack set is a pure function of (TFT bytes, registry, hypothesis, seed-free code path) — byte-identical body re-run (NFR-1).

---

## 9. Output schema B — conversion ledger rows (`ayumi-conversion-ledger-row-v1`)

THE durable artifact: `data/rsi/conversions/conversion-ledger-<cycle_id>.jsonl` — append-only, atomic + checksum sidecar, one row per attempt (or per inert/halt event). Exact shape:

```jsonc
{
  "schema": "ayumi-conversion-ledger-row-v1",
  "ledger_row_id": "<sha256[:16] of body>",
  "cycle_id": "<…>", "run_id": "<…>", "code_commit": "<…>",
  "attempted_at_utc": "<ISO-8601>",          // header-only for determinism
  "hypothesis_id": "<…>", "novelty_id": "<…>", "source_class": "MINED",
  "stack_id": "<…>",
  "eligibility_lock": {"lock_ref": "<path>", "population_sha256": "<…>",
                       "verified": true},
  "evaluation_partition": [
    {"source_class": "live-emitted", "window": ["<start>", "<end>"],
     "cells": ["sq-vol@live-…"], "n": 214}
  ],
  "paired_comparison": {
    "cell_set": ["sq-vol@live-…"],           // identical before/after (C1)
    "before": {"n": 214, "mean_r": -0.11, "mean_r_gross": -0.04},
    "after":  {"n": 61,  "mean_r": 0.06,  "mean_r_gross": 0.12},
    "delta_r": 0.17,
    "after_subset_of_before": true,
    "h1_h2_disclosure": {"before": "insufficient-halves", "after": "insufficient-halves"}
  },
  "clauses": {
    "C1_paired_same_cell": "PASS",
    "C2_flip_negative_to_positive": "PASS",
    "C3_min_effect_delta_ge_0_10R": "PASS",
    "C4_oos_trades_ge_30": "PASS",
    "C5_floors_intact": "PASS",
    "C6_eligibility_locked": "PASS"
  },
  "verdict": "CONVERTED",                    // CONVERTED | NOT-CONVERTED | INERT | HALT
  "failure_reason": null,                    // e.g. "C3 delta 0.08 < 0.10" | "C4 n_after=29 < 30"
  "conversion_ref": "conv-<row_id[:12]>",    // cross-ref: ledger_v2 conversion_links + scorecard
  "before_after_artifact_refs": ["<stack path>", "<lock path>"]   // NFR-3: "every conversion cites before/after artifacts"
}
```

Run summary (`<out_dir>/runs/<run_id>/summary.json`) adds the mortality block B5 consumes: `{"attempts": N, "converted": n1, "not_converted": n2, "inert": n3, "halted": n4, "mortality": 1 − n1/N, "clause_failure_histogram": {...}, "no_eligible_hypotheses": false}` — and `no_eligible_hypotheses: true` with `attempts: 0` for an honestly empty cycle (§1.7). Write-back bridge: for every non-halt row, `ledger_v2.record_verdict(hypothesis_id, verdict, artifact_refs, conversion_links=[ledger_row_id], source_class=…, novelty_id=…, partition_record_ref=…)`; HALT rows also write back (verdict `HALTED`) — retest clock preserved by `ledger_v2` as built (Q8 ruling).

---

## 10. Failure modes & honest reports (each with detection + behavior)

| # | Failure | Behavior |
|---|---|---|
| 1 | **Inert stack** (removes 0 rows / Δ≈0 on discovery) | `INERT` ledger row + loud run-report entry; NO evaluation read; counts in the mortality denominator (Q8 default) — never silent (RSI2-7: "Inert filter stacks loudly reported") |
| 2 | **Empty eligibility population** (0 evaluation trades for a registered hypothesis at lock time) | Lock refused for that hypothesis with `no-population` reason; listed on the run report; other hypotheses proceed; never silent |
| 3 | **Zero eligible hypotheses in the cycle** (today's reality: 0 intake) | Honest `no_eligible_hypotheses` run report, mortality `0/0`; valid outcome (A4 posture); run exits 0 — not an error |
| 4 | **After-filter n < 30** | NOT-CONVERTED (`below-minimum`) row — recorded mortality, not dropped |
| 5 | **Before n < 30** | NOT-CONVERTED (`thin-baseline`) row (Q3 default) |
| 6 | **Δ < +0.10R or no flip** | NOT-CONVERTED with clause detail — the most common honest outcome (§9 boundary test) |
| 7 | **Floors drift** (rr anchor hash ≠ registered) | HALT + defect card (Q7 default): cycle block; all in-flight conversions invalid; Owner-owned floor changed mid-cycle is a process event, not a mortality datapoint |
| 8 | **Eligibility mutation mid-cycle** (live trade arrives / trade removed / outcome mutated) | `EligibilityLockError` → HALT row + cycle block + defect; affected hypotheses quarantined pending re-partitioning (§8) |
| 9 | **Partition violation at conversion** (evaluation window intersects a registry span, incl. registry growth mid-cycle) | `PartitionError` → HALT row naming the overlapping span + cycle block (§8 L136 verbatim behavior) |
| 10 | **Partition violation at selection** (selection row outside registered discovery spans) | `SelectionPartitionError` → HALT + cycle block; the lab never extends its own playground |
| 11 | **Excluded axis used by a predicate** (per-cohort <80% coverage) | Predicate inadmissible in that cohort; candidate dropped from the universe with `admissibility` report (RSI2-16; conforming-consumer duty). Stack wholly inadmissible → `inert`-class report, no evaluation read |
| 12 | **Re-run drift** (non-determinism) | Guarded by design (§1.6): sorted iteration, `sort_keys`, header-only wall clock, seeded-free pure path; byte-identical body test |
| 13 | **Second lock for same (cycle, hypothesis)** | `EligibilityLockError` at creation — re-locking is re-baselining; restart under a new cycle_id or fix forward |

---

## 11. Red-side proofs the build must demonstrate (spec §9 mapping)

| Proof | Test (file → case) | Asserts |
|---|---|---|
| **Partition violation HALTS (conversion side)** | `test_conversion.py`: plant an evaluation window overlapping a registry span | `PartitionError` raised; HALT row present with the overlapping span named; run exits non-zero; NO further attempts after the block (§8 L136) |
| **Partition violation HALTS (selection side)** | `test_filterlab.py`: row outside registered span | `SelectionPartitionError`; HALT row; cycle block |
| **Failing conversion REPORTED not dropped** | `test_conversion_ledger.py`: planted stack, Δ=+0.03, no flip (before −0.05 → after −0.02) | `NOT-CONVERTED` row PRESENT in the ledger with clause detail; mortality tally counts it; write-back row exists with `conversion_links=[row_id]` |
| Remove-only invariant | `test_filterlab.py`: force a predicate type that would add rows | `CompositionError`; after ⊆ before asserted on every evaluation (§9 L141) |
| Minimum-effect boundary | `test_conversion.py`: planted Δ exactly +0.10R → CONVERTED; +0.099R → NOT-CONVERTED (§9 L144) | inclusive boundary as specified |
| C4 boundary | `test_conversion.py`: n_after = 29 → NOT-CONVERTED; 30 → passes C4 | threshold exact |
| Lock enforcement | `test_eligibility.py`: delete/insert one trade; mutate one `outcome_r`; tamper lock file; grow registry into the window | `EligibilityLockError` each; HALT rows; no silent re-baseline |
| Inert loud reporting | `test_filterlab.py` + `test_conversion_ledger.py`: stack removing 0 rows | inert flag on stack record; `INERT` ledger row; evaluation reader untouched (read-count stub = 0); denominator includes it |
| Consumer gate (RSI2-4) | `test_contract_filterlab_consumer.py`: schema drift, missing field, bad provenance, skipped coverage consultation | raises `TftContractError` — the filter-lab consumer is now gated like the mining consumer |
| Determinism | `test_conversion_ledger.py`: run twice on a fixture | byte-identical ledger/stack/summary bodies (header wall-clock normalized) |
| Write-back integrity | `test_conversion_ledger.py`: verdict rows via `ledger_v2` | REQUIRED_V2_FIELDS satisfied; conversion_links populated; retest clock preserved |

---

## 12. Build decomposition (≤3 SP total — milestone structure for build card 0be893a9-c268-40ca-be12-e98494a87ddd)

| Card | Scope | Files | Exit proof |
|---|---|---|---|
| **B3-1 (1 SP)** — filter-lab core + consumer gate | §4 + §8 + §5-selection: predicate vocabulary, remove-only composition (depth ≤3), greedy forward selection on discovery (span-checked), inert detection, `ayumi-filter-stack-v1` records; RSI2-4 filter-lab consumer test | `filterlab.py`, `test_filterlab.py`, `test_contract_filterlab_consumer.py` | remove-only invariant test; depth cap; every-intermediate-emitted count assert; selection-span HALT; byte-identical stack set; consumer gate green |
| **B3-2 (1 SP)** — eligibility lock + conversion clauses | §6 + §7 + §5-conversion: lock creation/verify (`EligibilityLockError`), paired same-cell evaluation, C1–C6, verdict classification, floors check via `stageb._rr_floor_anchor` | `eligibility.py`, `conversion.py`, `test_eligibility.py`, `test_conversion.py` | clause boundary tests (Δ=0.10 inclusive, n=29/30, flip signs); lock mutation/registry-growth HALTs; evaluation-overlap HALT |
| **B3-3 (1 SP)** — ledger + CLI + end-to-end red-side proofs | §9 + §10: all-attempts ledger rows + mortality tally, `ledger_v2` write-back bridge, `convert.py` CLI (lock → select → attempt → ledger → write-back → summary), e2e on fixtures + real-data smoke (honest `no_eligible_hypotheses` run against the current zero-intake backlog + B1 TFT sample) | `conversion_ledger.py`, `convert.py`, `test_conversion_ledger.py` | failing-conversion-reported-not-dropped proof; partition-violation-halt proof e2e; mortality histogram; ledger_v2 bridge fields; byte-identical body re-run; real-data smoke report |

Order 1→2→3 (each depends on the previous). Cards 1–2 are pure artifacts (no Desk coordination); card 3 owns the only cross-module write (`ledger_v2` verdicts — additive, already landed). Total ≤3 SP, matching §7's decomposition discipline.

---

## 13. Spec ambiguities FLAGGED to Ava (design does not silently resolve these)

| # | Ambiguity | Design default (implemented unless overruled) |
|---|---|---|
| Q1 | "OOS expectancy" does not pin **net vs gross R** (rows carry both `outcome_r`/`outcome_r_gross`) | Net `outcome_r` is the expectancy (consistent with B2 mining `mean_r`); gross reported alongside in every row |
| Q2 | "Paired same-cell comparison" — cell-set pairing with subset relation, or trade-level pairing of before/after matches? | Cell-set pairing + `after ⊆ before` (the only coherent reading under remove-only composition; trade-level pairing is undefined when the stack removes trades) |
| Q3 | "≥30 OOS trades" — minimum on the **after-filter** population, the before population, or both? | `n_after ≥ 30` hard gate (the filtered claim's denominator); `n_before < 30` → NOT-CONVERTED `thin-baseline` |
| Q4 | Predicate **operator vocabulary** is unspecified (`==` only, or negation too?) | `{ "==", "!=" }` (`!=` = remove-all-but-value; both remove-only); one-bit widening of the candidate space, auditable per predicate |
| Q5 | Greedy **selection objective** and stop rule are unspecified (max Δ? max n? plateau?) | Maximize `expectancy_delta`; tie-breaks n_kept desc, stack_id asc; stop at depth 3 or plateau; selection-side floor n_kept ≥ 30 (recorded, not winnable) |
| Q6 | **Lab inputs**: registered hypotheses only, or also profile-ranked-but-unregistered candidates (the sq-vol 02:00 lead is ranked, calibrated, H1/H2-flagged, NOT intaken per Q2)? | Registered hypotheses ONLY — the lab must not become a pre-registration side door. If Ava wants unregistered candidates lab-tested, that needs an explicit ruling (it touches the firewall) |
| Q7 | **Floors-intact failure class**: HALT+defect (global invalidation) or a per-attempt NOT-CONVERTED row? | HALT + defect card + cycle block: floor drift is Owner-owned config change invalidating every in-flight comparison |
| Q8 | Do **inert stacks** burn an evaluation read (guaranteed-failure mortality row) or report-only? | `INERT` ledger row WITHOUT evaluation read (Δ=0 is knowable from discovery); counts in the denominator; the loud report is the honesty mechanism the spec names |
| Q9 | **Live accumulation vs cycle lock**: live trades arriving mid-cycle — admitted to the current cycle's evaluation or held for the next lock? | Held for next cycle's lock (accumulation across cycles); admission mid-cycle would contradict "locked at cycle start" |
| Q10 | "Depth ≤3" — does depth count **predicates**? And survivor-direction stacks: remove the complement (keep winners)? | Depth = predicate count ≤3; survivor stacks remove the complement of the tuple match (both directions remove-only); loser is the common case |

Also noted (not ambiguities, orchestrator-owned): B0 manifest not yet landed, so `b0-exactly-replayable` evaluation sources cannot be exercised until it does — the design implements the vocabulary now (Q3 ruling encoded in `partitions`), live-emitted is the only real source today; the registry-growth re-check (§5) is the guard for B0/mining landing mid-cycle. The R:R floor source-line anchor (`stageb._rr_floor_anchor`) is imported, never re-implemented, in B3.

---

## Appendix A — verbatim spec excerpts

See `spec-excerpts.md` (same directory) — full verbatim quotations with line numbers for: S2 (L35), RSI2-4 (L67), RSI2-5 (L68), RSI2-6 (L69), RSI2-7 (L70), RSI2-9 (L72), RSI2-13 (L76), RSI2-14 (L56), §2 non-goal (L47), §5 architecture + rationale (L92/L100), §8 failure rows (L133/L136), §9 test items (L141/L144), §10 A5 (L155), NFR-3 (L82).

## Appendix B — verification performed

- `git log`/`git diff --stat`: HEAD `b6577d1d`; the task envelope's `3be77b53` (first-mining-run report commit) IS an ancestor; **zero changes** in `docs/specs/ayumi-rsi-cycle-v2-1.1.0.md` and `scripts/rsi_v2/` between `3be77b53` and HEAD — all B1/B2 surfaces read here are the surfaces the build will modify beside.
- All B2 modules B3 builds on were read in full (`contract.py` 182 L, `partitions.py` 300 L, `backlog_intake.py` 366 L, `ledger_v2.py` 160 L) plus `mining.py` (config + axes) and `features.py` (vocabularies); `stageb._rr_floor_anchor` read at its definition (L119–159).
- Tests directory inspected: `test_contract_mining_consumer.py` exists; **no filter-lab consumer test exists** — the RSI2-4 exit gate is half-built, and B3-1 completes it (new file only).
- First mining run report cross-checked against the registry pointer (`data/rsi/partition_registry.json` + sidecar present): 300 discovery spans recorded, immutable — the selection-side span checks in §5 have real data to check against.
- No code changed anywhere; no services started; no external messages. Evidence dir contains this design, `spec-excerpts.md`, and `README-sources.md` — **uncommitted by design** (read-only research lane; commit at review acceptance).
