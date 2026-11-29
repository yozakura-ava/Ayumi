# README-sources — B3-design evidence receipts (card 41ca0648-e82b-4756-9b0e-7864a9ecac4f)

Designer: Satsuki · 2026-11-24 · Research lane: READ-ONLY (no code changed, no tests run, no live services touched). This directory is UNCOMMITTED by design — Ava commits at review acceptance (850def7f lesson: untracked = at-risk).

## Deliverables in this directory

| File | Contents |
|---|---|
| `rsi2-b3-implementation-design.md` | The implementation design: module layout (no B1/B2 file modified), data-flow diagrams, filter-lab core (remove-only predicates, greedy selection, depth ≤3, every intermediate emitted), eligibility-lock mechanism, six conversion clauses, exact output schemas (`ayumi-filter-stack-v1`, `ayumi-conversion-ledger-row-v1`, `ayumi-eligibility-lock-v1`), 13 failure modes, red-side proof table, 3×1-SP build decomposition, 10 flagged ambiguities (§13) |
| `spec-excerpts.md` | Verbatim spec citations with line numbers (RSI2-7 @ L70, RSI2-14 @ L56, S2 @ L35, RSI2-4/5/6/9/13, §2 L47, §5 L92–100, §8 L133/135/136, §9 L141/144, A5 L155, NFR-3 L82) + the Q3 orchestrator ruling from card cbb10b9a |
| `README-sources.md` | This receipt file |

## Sources read (all verified before designing)

| # | Source | Path / locator | Lines | What was verified |
|---|---|---|---|---|
| 1 | Spec of record v1.1.0 | `/home/<user>/projects/Ayumi/docs/specs/ayumi-rsi-cycle-v2-1.1.0.md` | 159 | Read in full; RSI2-7/14 quoted verbatim with line numbers; unchanged since `3be77b53` (see git verification below) |
| 2 | TFT read contract | `/home/<user>/projects/Ayumi/scripts/rsi_v2/contract.py` | 182 | Read in full: `open_tft`/`iter_rows`/`cohort_coverage`/`excluded_features`, `REQUIRED_TRADE_FIELDS`, `COVERAGE_FLOOR=0.80`, `TftContractError`; conforming-consumer coverage-consultation duty (design §1.2) |
| 3 | Partition registry module (B2) | `/home/<user>/projects/Ayumi/scripts/rsi_v2/partitions.py` | 300 | Read in full: `record_discovery` hash-immutability, `verify_registry` (mutation → `PartitionError`), `all_spans`, `evaluation_conflicts` (inclusive overlap), `check_evaluation_source` (Q3 vocabulary `b0-exactly-replayable` / `live-emitted` already encoded) |
| 4 | Backlog intake (B2) | `/home/<user>/projects/Ayumi/scripts/rsi_v2/backlog_intake.py` | 366 | Read in full: 8-step chain; `canonical_tuple` (Q4); frozen gates `{rr_floor_hash, config_hash, population_lock}` (C5/C6 compare against these); `MINIMUM_EFFECT_R_FLOOR=0.10` (reused by clause C3); `load_hypotheses` (B3's input reader) |
| 5 | Findings ledger v2 (B2) | `/home/<user>/projects/Ayumi/scripts/rsi_v2/ledger_v2.py` | 160 | Read in full: `record_verdict(..., conversion_links=...)` — REQUIRED_V2_FIELDS includes `conversion_links` ("B3 fills" per module docstring); retest-clock preservation |
| 6 | Mining core (B2) | `/home/<user>/projects/Ayumi/scripts/rsi_v2/mining.py` | ~260 | Header + config + `AXIS_VALUE_FIELD` read (predicate vocabulary inheritance, §4); split/cohort minimums (the 30-floor inheritance for §4 selection floor) |
| 7 | Feature vocabulary (B1) | `/home/<user>/projects/Ayumi/scripts/rsi_v2/features.py` | ~380 | `FEATURE_KEYS` (17) / `PROVENANCE_KEYS` (11 axes) read; blocked-feature semantics (`spread_percentile` blocked → no predicates on that axis, RSI2-16) |
| 8 | R:R floor anchor | `/home/<user>/projects/Ayumi/scripts/rsi_cycle_runner_stageb.py` L119–159 (+L14, L67) | — | `_rr_floor_anchor()`: Owner-owned R:R floor 1.5, version-hash anchored to the source line in a repo spec — this IS the "R:R floor hash" of clause C5; import precedent at `replay.py` L217 (never re-implemented) |
| 9 | First mining run report | `/home/<user>/projects/Ayumi/data/reports/rsi2-first-mining-run-2026-11-24.md` | 18 | Batch `aad7e665d4fbd65c`: 300 splits, 2 calibration-PASS (sq-vol entry_hour=2, H1/H2 `insufficient-halves`), **0 backlog intake** (Q2 ruling) → the first real B3 run is honestly attempt-less (design §1.7, §10 row 3); registry at `data/rsi/partition_registry.json` (+ `.sha256` sidecar) present with 300 immutable discovery spans |
| 10 | B2 exemplar design | `/home/<user>/projects/Ayumi/docs/designs/rsi2-b2/rsi2-b2-implementation-design.md` (`b36dac46`) | ~250 | Read in full — structure followed (sources table, module layout, data flows, failure modes, decomposition, flagged ambiguities, appendices) |
| 11 | B2 card rulings | workboard card `cbb10b9a-0d8e-4ebb-bfbd-886778cd877b` (metadata.comments) | — | Q1–Q8 rulings read; **Q3 ruling adopted verbatim** as B3's evaluation-source policy; Q2 ruling (unstable-but-calibrated never auto-registered) is why the lab's inputs are registered hypotheses only |
| 12 | B2 evidence dir (format receipt) | `/home/<user>/projects/Ayumi/data/research/rsi2-b2-design/` | — | 3-file layout (design + spec-excerpts + README-sources) mirrored here |

## Git verification (2026-11-24)

- `git log --oneline -5` → HEAD `b6577d1d` ("merge: card 79b6a92a live BlendForwardTestRunner attachment …").
- Task envelope said main @ `3be77b53`: `git merge-base --is-ancestor 3be77b53 HEAD` → true; `git log --oneline 3be77b53..HEAD | wc -l` → 5 commits (79b6a92a live-emission attach fix + docs/closeout).
- **`git diff --stat 3be77b53..HEAD -- docs/specs/ayumi-rsi-cycle-v2-1.1.0.md scripts/rsi_v2/` → EMPTY**: the spec and every B1/B2 module this design builds beside are byte-identical to the envelope revision. Design is made against the exact code the build will modify beside.
- Working tree: tracked files clean; untracked data dirs only (normal research-lane state). This directory is untracked, intentionally.

## Checks performed on the deliverable

- Every spec quotation in `spec-excerpts.md` verified against the committed file with `grep -n` line-number confirmation (incl. `cat -A` spot-check of L47/L67/L82/L92/L93).
- Design AC coverage self-check: module layout (§2) ✓; data-flow diagrams (§3) ✓; exact output schemas — intermediate stack records (§8) + conversion ledger rows (§9) + lock (§6) ✓; eligibility-lock mechanism — how locked / how enforced / what a violation raises (§6) ✓; failure modes — inert stacks, empty populations, partition-violation HALTs, sub-30 OOS (§10, 13 rows) ✓; red-side proofs — partition violation halts + failing conversion REPORTED not dropped (§11, 11 proofs) ✓; build decomposition ≤3 SP as milestones for card 0be893a9 (§12) ✓; ambiguities flagged (§13: Q1–Q10, defaults stated, none silent) ✓.
- HR5 respected: no tests written/run, no code changes, full suite untouched (Owner-gated). HR50 respected: searches scoped to named files/directories only (`docs/specs/`, `docs/designs/rsi2-b2/`, `scripts/rsi_v2/`, `data/reports/`, `data/rsi/`, `scripts/rsi_cycle_runner_stageb.py`); no root-scoped walks.

## Flagged ambiguities (summary — full statements + defaults in design §13)

Q1 expectancy net-vs-gross · Q2 "paired" reading · Q3 ≥30-OOS denominator · Q4 predicate op vocabulary · Q5 selection objective + stop rule · Q6 lab inputs = registered hypotheses only? · Q7 floors-drift failure class (HALT vs mortality row) · Q8 inert stacks: evaluation read or report-only · Q9 live accumulation vs cycle lock · Q10 depth semantics + survivor-direction removal. Ten flagged (B2 bar was 8); all carry stated defaults.

## Handoff

- Completion comment posted on card `41ca0648-e82b-4756-9b0e-7864a9ecac4f` ("B3 DESIGN COMPLETE — ready for orchestrator review") with deliverable paths, flagged ambiguities, and line counts.
- STOP condition honored: Ava reviews and rules the ambiguities; Tsubaki builds only after design approval (build card `0be893a9-c268-40ca-be12-e98494a87ddd` milestone structure = design §12's 3×1-SP decomposition).
- Line counts at write time: design 373 L · spec-excerpts 108 L · README-sources 51 L.
