# Build plan — card 88900271-4441-46fc-a3c3-6ba76ca038e2

**Title:** [BUILD][AYUMI] wire full_window into experiment harness path + fail-loud guards
**Branch:** `build/88900271-full-window-wiring` (off `origin/main` @ 7381da98)
**Worktree:** `/home/ava-agent/projects/Ayumi/wt/88900271-full-window-wiring`
**Sprint:** reina-2026-12-07-005 · BQES-SH · 2.5 SP
**DELEG-REF:** reina sprint reina-2026-12-07-005 card 88900271-4441-46fc-a3c3-6ba76ca038e2

## Objective (from the dispatch envelope)

Close the material gap the M1–M5 verification sweep (b61742a4) found:
`full_window` (aa278334, merged 7381da98) has **no production caller** —
`scripts/rsi_cycle_runner_stageb.py` still defaults `--max-bars 8000` and
never imports `data_admission`. Plus the I-14 zero-signal guard and three
review LOWs.

## Ground truth verified at main 7381da98 (read-only checks performed)

* `scripts/rsi_cycle_runner_stageb.py:1282` — `--max-bars` default 8000;
  `cap = 300 if args.smoke else args.max_bars` (:1299); `_apply_cap`
  (:573-581) keeps `rows[-cap:]`; `load_window` plumbs `cap` into per-window
  meta; review JSON carries `bar_cap_per_cell` + a truncation disclosure
  (`bar_budget.disclosure`, :1600-1610) and `main()` writes the JSON
  atomically and returns 0 (:1635-1638).
  Precedent for loud failure: `cycle_findings.inert_parameter_guard_fails`
  + `loud_fail`.
* `src/forex_bot/data_admission.py` — `evaluate_rules` (:120) /
  `check_admission` (:219) / `assert_admitted` (:252, raises
  `DataDepthError`) accept keyword-only `full_window`; loud
  `FULL-WINDOW-BYPASS` statement; `MIN_WINDOW_MONTHS` time floor RETAINED;
  `admission_report` (:273) does NOT plumb `full_window` (LOW to fix).
* `src/forex_bot/quant/experiment_ledger.py` — `wrap` (:413) writes
  `attempt_started` with NO init-row precondition (LOW); `instantiate`
  (:277) is the idempotent init-row writer; `reconcile` (:517) has no
  starts-without-init flag (LOW).
* `src/forex_bot/quant/dsr_integration.py` —
  `annotate_wf_results_with_dsr` (:273) / `_effective_n_annotation` (:233)
  accept `effective_n_trials` with only an `int >= 1` guard — no
  effective>nominal guard (LOW).

### Environment facts that shaped the design (verified live, not assumed)

* The live DuckDB market DB (`data/ayumi_market.duckdb`) exposes table
  **`bars`** (`timestamp_utc, symbol, timeframe, open, high, low, close,
  volume, spread_pips, is_holdout`) — **not** `market_bars`; `market_bars`
  lives in TimescaleDB (no DSN available in this environment:
  `AYUMI_DATABASE_URL` unset, `/etc/credstore/AYUMI_DATABASE_URL` absent).
* The duckdb snapshot holds only the **recent** part of the history:
  `XAUUSD/M15` = 8 979 bars, 2026-06-29 … 2026-11-11 (~4.4 months).
  The pre-duckdb history lives in the frozen git-tracked CSV
  `data/exports/market_bars_deep/XAUUSD_M15_full.csv`
  (50 010 bars, 2024-09-06 … 2026-10-26 ≈ 25.7 months) — that is exactly
  why the runner composes CSV-prefix + duckdb-suffix.
  ⇒ A duckdb-only admission depth would ALWAYS fail the retained
  `MIN_WINDOW_MONTHS = 12` floor even under `full_window=True`
  (the bar-count floor is bypassed, the honest time floor is not), i.e.
  `--full-window` could never run. The admission surface therefore has to
  measure the depth of the data the runner ACTUALLY walks (CSV ∪ duckdb).

## Work items (all four, single commit)

### 1. Runner full-window wiring — `scripts/rsi_cycle_runner_stageb.py`

* New `--full-window` flag, **mutually exclusive** with `--max-bars`
  (loud `argparse` error when both are given; `--smoke` + `--full-window`
  is also refused loudly — smoke truncates to 300 bars, the full window
  truncates to nothing).
* `--max-bars` default becomes `None` (sentinel) so "not given" is
  distinguishable from "given 8000"; the **effective** cap is
  `300 if smoke else (max_bars if max_bars is not None else 8000)`, so the
  default path is byte-identical to current main (cap 8000 / smoke 300).
* With `--full-window`: `cap = None` ⇒ `bars_truncated` false, per-window
  `bar_cap` null, `bar_cap_per_cell: null`, and the truncation disclosure
  is replaced by a **full-window statement**.
* The aa278334 gate is ACTUALLY called, fail-loud, **before any cell
  runs**:
  `data_admission.assert_admitted(conn, SYMBOL, "M15", full_window=True)`
  over a duckdb connection whose `market_bars` view is the **union** of
  the frozen CSV history and the duckdb snapshot for `XAUUSD/M15`
  (deduped on bar timestamp) — i.e. the depth of the window the run
  actually walks. `DataDepthError` ⇒ admission-failure review JSON is
  still written and `main()` returns non-zero (2).
* Recorded in the review JSON: `full_window: true`,
  `full_window_admission` (the FULL-WINDOW-BYPASS statement, the admission
  status summary, passed flag, bar count, window months, window
  start/end), `bar_cap_per_cell: null`.

### 2. Zero-signal guard (I-14) — `scripts/rsi_cycle_runner_stageb.py`

* Pure helper `zero_signal_lanes(cells)` ⇒ sorted list of cell keys whose
  `signal_count == 0` (unit-testable, no I/O).
* After the cells loop: any zero-signal lane ⇒ the lane names are printed
  to stdout, `cycle_findings.zero_signal_lanes` lists them,
  `cycle_findings.loud_fail` is true, the review JSON is **still written**,
  and `main()` returns non-zero (3).
* `--allow-zero-signals` records an explicit waived marker in the JSON
  (`cycle_findings.zero_signal_waiver`) and exits 0.

### 3. LOW hardening

* `data_admission.admission_report(conn, symbols, timeframes, *,
  full_window=False)` plumbs the flag into `check_admission`.
* `data_admission.fetch_depth` gains a **duckdb branch** (the market_bars
  surface is TimescaleDB-only; the runner's snapshot is duckdb and has no
  `market_bars`/`broker`/`open_time`). The psycopg2 branch is unchanged
  byte-for-byte.
* `experiment_ledger.LedgerNotInstantiated` (new named error):
  `wrap` raises it — before any row is written and before the child is
  spawned — when the ledger has no valid init row; the message states the
  fix (call `instantiate` first).
* `experiment_ledger.reconcile` gains a `starts_without_init` flag in its
  report (read-only change) counting `attempt_started` rows that have no
  preceding init row (and listing their run ids); `format_report` shows it.
* `dsr_integration.annotate_wf_results_with_dsr` raises `ValueError` when
  `effective_n_trials > n_trials` (nominal), naming BOTH counts; equal or
  smaller values annotate exactly as before.

### 4. Caller contract (documentation only)

* Docstring on the runner's `--full-window` flag and on
  `experiment_ledger.wrap` state that experiment dispatch callers must pass
  `full_window=True` + `effective_n_trials` explicitly and must state the
  window in the ledger conditions record. No caller wiring (outside the
  manifest).

## Files touched (allowed manifest only)

* `scripts/rsi_cycle_runner_stageb.py`
* `src/forex_bot/data_admission.py`
* `src/forex_bot/quant/experiment_ledger.py`
* `src/forex_bot/quant/dsr_integration.py`
* `tests/unit/test_data_admission.py`
* `tests/unit/quant/test_experiment_ledger.py`
* `tests/unit/quant/test_dsr_integration.py`
* `data/bqes2/88900271-4441-46fc-a3c3-6ba76ca038e2/` (artifacts + new
  guard test file)

## Tests (targeted, scoped — HR5; never bare `pytest tests/`)

```
TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest \
  bash scripts/run_test_scope.sh tests/unit/test_data_admission.py
TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest \
  bash scripts/run_test_scope.sh tests/unit/quant/test_experiment_ledger.py
TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest \
  bash scripts/run_test_scope.sh tests/unit/quant/test_dsr_integration.py
TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest \
  bash scripts/run_test_scope.sh \
  data/bqes2/88900271-4441-46fc-a3c3-6ba76ca038e2/test_zero_signal_guard.py
```

stdout captured to `/tmp` FIRST, copied into
`data/bqes2/88900271-4441-46fc-a3c3-6ba76ca038e2/test-output.txt` AFTER
(the repo conftest guards `data/` writes).

Quality gate on the COMMITTED branch:

```
python3 scripts/builder_quality_gate.py --git-diff \
  --workspace /home/ava-agent/projects/Ayumi/wt/88900271-full-window-wiring
```

## Deviations / judgement calls (recorded, all deliberate)

1. **Admission surface = CSV ∪ duckdb union, not duckdb alone.** The
   envelope says "use the MarketBars duckdb connection; … open one against
   the same snapshot path". A duckdb-only depth is ~4.4 months of
   `XAUUSD/M15` (verified live) and would ALWAYS fail the retained
   12-month `MIN_WINDOW_MONTHS` floor, so `--full-window` could never
   run — the card's own objective. The admission connection is therefore a
   duckdb connection **against the same snapshot path** whose `market_bars`
   view also includes the frozen CSV history the runner walks; depth is
   measured on the union (deduped by bar timestamp). If the CSV is absent
   the surface degrades to duckdb-only and the gate fails loudly (correct).
2. **`--max-bars` default changed to the `None` sentinel** so that
   "explicitly given" is detectable for the mutual-exclusion check. The
   effective default cap (8000) and the smoke cap (300) are unchanged, so
   the default path stays byte-identical.
3. **Ledger tests updated.** `wrap` now requires an initialised ledger
   (the LOW). Existing ledger tests that call `wrap` on a fresh ledger are
   updated to `el.instantiate()` first (the ledger file is a tmp_path
   fixture — the live ledger is never touched) and their row-count
   assertions account for the init row. New tests pin the refusal.
4. **Exit codes:** `main()` returns 2 for admission failure and 3 for the
   zero-signal guard (both non-zero as required); the waiver and the
   default path return 0.

## Resume note

None needed — the build completed on a single branch commit; see
`test-output.txt` (test tails + quality-gate verdict) and
`verification-grep.txt`.

---

# As-implemented addendum (2026-12-07, exec-finish pass)

## Final design as implemented
- **Admission surface for `--full-window`:** a dedicated DuckDB connection
  (`_build_full_window_admission_connection`) exposing a `market_bars` VIEW
  over the UNION of the frozen CSV history and the duckdb snapshot bars.
  NOT TimescaleDB — its DSN is unavailable in this environment, and the
  snapshot alone is only ~4.4 months deep, which would fail the depth
  proxy for the full window.
- **Runner flags:** `--max-bars` default is now `None`; the effective
  default (8000) and smoke default (300) are resolved inside `main()`.
  `--full-window` is mutually exclusive with BOTH `--max-bars` and
  `--smoke` (argparse conflict guards).
- **Admission gating:** with `--full-window`,
  `data_admission.assert_admitted(conn, SYMBOL, "M15", full_window=True)`
  runs BEFORE any cell. Admission refusal exits with code 2.
- **Zero-signal guard (I-14):** a cell producing zero signals fails the
  cycle with exit code 3 and a fail-loud message, waivable only by
  explicit `--allow-zero-signals` (waiver recorded in cycle findings as
  `zero_signal_lanes` + `zero_signal_waiver`).
- **Ledger wrap() precondition:** `wrap()` calls
  `_assert_ledger_instantiated(LEDGER_PATH)` before writing/spawning;
  a ledger with no rows or rows without an init row raises
  `LedgerNotInstantiated` (message names the `ledger-instantiated`
  event and the instantiate CLI command) with ZERO rows written and NO
  child spawned.
- **DSR effective-n guard:** `deflated_sharpe_ratio` /
  `generate_tier_ranking` raise `ValueError` naming both counts when
  `effective_n_trials > n_trials` (and for non-int/<1 values).

## Test results (final round, all targeted via run_test_scope.sh)
- tests/unit/test_data_admission.py — 30 passed
- tests/unit/quant/test_experiment_ledger.py — 31 passed
  (round 1: 1 failed, 30 passed — empty-ledger refusal message lacked
  the `ledger-instantiated` event name; fixed in
  src/forex_bot/quant/experiment_ledger.py, implementation-side fix,
  no test weakened)
- tests/unit/quant/test_dsr_integration.py — 46 passed, 1 skipped
- data/bqes2/88900271-.../test_zero_signal_guard.py — 16 passed

## Quality-gate verdict
- Pre-commit run (staged diff, TEST_SCOPE_PY_PYTEST pointed at the
  .venv pytest): **PASS** — ruff, mypy, path_constant_consistency,
  unwired_function, targeted_test all green.
  Report: data/ops/quality_gate_reports/20261207T020056.json
  (First gate invocation aborted fail-closed: no changed files, because
  the changes were unstaged; a second aborted once because targeted_test
  subprocesses used /usr/bin/python3 without pytest until
  TEST_SCOPE_PY_PYTEST was exported for the gate itself.)
- Committed-branch verdict: appended to test-output.txt (see tail).

## Deviations from the original plan (all deliberate)
1. DuckDB view (CSV ∪ snapshot) instead of TimescaleDB (DSN unavailable;
   snapshot-only depth ~4.4 months insufficient).
2. `--max-bars` argparse default `None`, effective default resolved in
   `main()` (8000; smoke 300).
3. `--full-window` mutually exclusive with BOTH `--max-bars` and `--smoke`.
4. Exit codes: 2 = admission refusal, 3 = zero-signal guard (unwaived).
5. `wrap()` requires an init row before any write or child spawn.
6. DSR `ValueError` on `effective_n_trials > n_trials` naming both counts.
