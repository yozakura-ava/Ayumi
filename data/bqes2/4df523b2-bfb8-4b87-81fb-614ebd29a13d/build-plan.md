# Build Plan — Card 4df523b2-bfb8-4b87-81fb-614ebd29a13d (Ayumi pre-flight M4)

min_windows ladder pin + effective-N recording.

Branch: `build/4df523b2-threshold-n` (from `origin/main` @ ca984fe8, worktree
`wt/4df523b2-threshold-n`). Single commit, no post-review appends.

## Scope

1. **Ladder pin tests** (tests/unit/quant/test_dsr_integration.py,
   `TestMinWindowsLadderPins`) — cite the 2026-12-07 owner ruling
   (ledger row `v2-owner-rulings-0001`):
   - `AggregateCriteria().min_windows_passed == 3`
   - `oos_gate.GateConfig().min_windows_passed == 3`
   - tier ladder `TIER_A/B/C_PAPER.min_windows_passed == [5, 4, 3]`
     (production/demo/paper order) + same for `dsr_integration.TIER_THRESHOLDS`.
   `go_nogo_criteria.py` itself zero-touch (pins live in the test file).

2. **Effective-N recording** (src/forex_bot/quant/dsr_integration.py,
   ADDITIVE ONLY):
   - `annotate_wf_results_with_dsr(..., effective_n_trials=None)` — explicit,
     per-run, keyword-only switch; never ambient config.
   - When given: DSR multiple-testing input flips to effective N
     (`dsr_pvalue`, `min_track_record` computed against it); annotated
     entries gain `dsr_effective_n_trials`, `dsr_n_convention`
     (`"effective-n"`), `dsr_n_convention_source` (B3 synthesis-v2 §3 C2 M6,
     owner-ratified 2026-12-07: "a hundred nominal trials collapse to 6 to
     8"), `dsr_nominal_n_trials`, `dsr_effective_n_ratio` (effective /
     nominal, None-safe), `dsr_effective_expected_max_sr`.
   - Default path: NO new keys — nominal outputs byte-identical.
   - `n_trials == 1` edge: both expected_max_sr fields 0.0, ratio 1.0, no
     division by zero.
   - Validation: `effective_n_trials` must be `int >= 1` (bools rejected).
   - Keyword threaded through `run_dsr_gate_on_report` /
     `write_combined_annotated_report` (keyword-only, additive).
   - Docstring records the convention source (B3 synthesis-v2 §3 C2 M6,
     owner-ratified 2026-12-07).

3. **Tests** — nominal-unchanged field-by-field pins, effective-N
   presence/absence, DSR-input flip, invalid-value rejection, report-runner
   threading, n_trials=1 edge, ladder pins.

## Zero-touch (verified via git diff origin/main...HEAD)

docs/research/oos-gate-research-2026-07-08.md, srmr_plus.py,
session_range_mean_reversion.py, experiment_ledger.py, oos_gate.py,
tests/unit/quant/test_experiment_ledger.py,
tests/unit/strategies/test_srmr_plus_pip.py, go_nogo_criteria.py.

## Verification

- Targeted tests (HR5): `TEST_SCOPE_PY_PYTEST=.venv/bin/pytest bash
  scripts/run_test_scope.sh tests/unit/quant/test_dsr_integration.py`
  → **40 passed, 1 skipped** (pre-existing real-reports skip) at committed
  HEAD BRANCH_TIP.
- Builder quality gate: `python3 scripts/builder_quality_gate.py --git-diff
  --workspace .../wt/4df523b2-threshold-n` with
  `TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest`
  → **9 passed, 0 failed** (report: data/ops/quality_gate_reports/
  20261207T004110.json). First gate run showed a targeted_test env miss
  (system python3 lacks pytest); resolved with the documented
  TEST_SCOPE_PY_PYTEST env var, no code change.

## Deviations

- None material. `run_dsr_gate_on_report` gained an
  `effective_n_trials` echo key in its wrapper dict (additive, only when
  the keyword is passed) so the per-run request is visible in the report
  wrapper, matching the "explicit, per-run" requirement.
