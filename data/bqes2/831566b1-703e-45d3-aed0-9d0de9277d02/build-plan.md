# Build plan — card 831566b1-703e-45d3-aed0-9d0de9277d02 (M3 ledger re-instantiation)

Branch: `build/831566b1-ledger` (worktree `wt/831566b1-ledger`, from `origin/main` @ a4476b92).
Binding spec: experiment-resourcing-plan.md §0 precondition 1 — every run records conditions
(instrument, timeframe, window, costs, comparison threshold, code revision) and writes
run-level events to a re-instantiated experiment ledger; identifier continuity
hypothesis → run → registry (B3 I-09/I-10).

## Scope
- CHANGE: `src/forex_bot/quant/experiment_ledger.py`, NEW `tests/unit/quant/test_experiment_ledger.py`.
- ZERO-TOUCH (verified unchanged, see verification-grep.txt): srmr_plus.py,
  session_range_mean_reversion.py, go_nogo_criteria.py, oos_gate.py, dsr_integration.py,
  tests/unit/quant/test_dsr_integration.py, tests/unit/strategies/test_srmr_plus_pip.py,
  hypotheses_ledger.py, scripts/reconcile_experiment_ledger.py.

## Design decisions
1. **instantiate()** — idempotent: fresh/empty ledger → writes exactly ONE
   `ledger-instantiated` row (schema_version, ts, code_commit); existing valid init row →
   no-op returning current state; corrupted/partial last line, rows-without-init, or
   duplicate init rows → `LedgerCorruptionError` (never append after garbage).
2. **Conditions required at admission** — `validate_conditions()` enforces
   instrument, timeframe, window{start,end}, costs{spread,slippage,commission},
   comparison_threshold (code revision = pre-existing `code_commit`). Missing any field →
   `ConditionsIncomplete` raised BEFORE any append, zero rows written — same fail-closed
   contract as the M1 pip guard. `wrap()` validates FIRST, before RUNS_DIR mkdir and
   before the child process is spawned.
3. **Identifier continuity in `_base_row`** — `hypothesis_id` (caller-supplied string),
   `candidate`, `lane` added; carried on EVERY event kind; wrap() passes the identical
   values to both the attempt_started and terminal rows.
4. **reconcile()** — counts init rows, flags duplicate `ledger-instantiated` rows, and
   flags attempt_started runs whose rows lack a `conditions` record or `hypothesis_id`.
5. **Terminal rows admitted through `admit_run_row`** — so the terminal row carries the
   conditions record + M1 `verified_pip_size` annotations together with the start row.

## Deviation (documented)
- `admit_run_row(conditions=None)` keeps the raw M1 admission API with conditions
  OPTIONAL at the row level, while `wrap()` (the run admission path) REQUIRES a complete
  conditions record. Reason: the ZERO-TOUCH M1 test `tests/unit/strategies/test_srmr_plus_pip.py`
  calls `admit_run_row(_row())` with no conditions and asserts success (its rows then get
  flagged by reconcile as "missing stated run conditions record", which is exactly the
  desired M3 observability for pre-M3 rows). Conditions supplied to `admit_run_row` are
  always validated pre-append.
- CLI `wrap` gained `--conditions-json` (and `--symbol/--pip-size/--hypothesis-id/
  --candidate/--lane`); omitting it fails closed via `wrap()`'s required-conditions path.
  New `instantiate` subcommand added.

## Verification
- Targeted tests (HR5): `scripts/run_test_scope.sh tests/unit/quant/test_experiment_ledger.py`
  → **22 passed** (test-output.txt).
- Regression on zero-touch M1 callers: `test_srmr_plus_pip.py` + `test_dsr_integration.py`
  → **69 passed, 1 skipped** (regression-output.txt).
- `scripts/builder_quality_gate.py --git-diff` run post-commit (see final report).
- Grep proof: verification-grep.txt (conditions validated pre-append; continuity in
  _base_row; reconcile extension; zero-touch files unchanged vs origin/main).

HANDOFF: ready for review.
