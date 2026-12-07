# Build plan — aa278334-c595-4c9f-9d03-9d8a4b7c659c (M5 pre-flight, I-13)

**Card:** full IS-window walk capability — remove the 8,000-bar cap for
experiment runs. AC: "Experiment/research path walks full IS window;
existing engine defaults unchanged."

**Binding spec:** experiment-resourcing-plan.md §0 precondition 1 (I-13) —
"full IS-window walk — extends beyond the 8,000-bar cap ... so sampling
bias is separated from regime shift".

**Branch/worktree:** `build/aa278334-full-window` (HR12a fresh worktree off
`origin/main`, never touching the shared main checkout).

## Ground truth (verified pre-build)

Two hardcoded bar-count caps:

- `src/forex_bot/data_admission.py` — `MIN_BARS {H1: 8_000, M15: 20_000, M5: 50_000}`
  (engine admission; "single source of truth; the fan-out runner reads THESE").
  `MIN_WINDOW_MONTHS = 12.0` is a separate TIME-depth rule (OR-branch).
- `src/forex_bot/factory/templates/catalog.py` — `ADMISSION_MIN_BARS
  {H1: 8_000, M30: 10_000, M15: 20_000, M5: 50_000}` (derived-CSV admission,
  source card a0165343).
- `tests/unit/test_data_admission.py` did not exist (created here).

## Design — capability, not end-to-end wiring

One shared implementation, two thin sites (no site drift):

1. `data_admission.evaluate_rules(..., *, full_window=False,
   min_bars=None)` — explicit per-call override. In `full_window` mode:
   bar-count floor bypassed, `MIN_WINDOW_MONTHS` time floor RETAINED,
   unknown timeframes still FAIL CLOSED, bypass is LOUD (reasons carry a
   `FULL-WINDOW-BYPASS: ...` statement naming the bypassed floor + card).
   `min_bars` parameter lets a caller site evaluate against its own floor
   table with identical semantics. Default path byte-identical to before.
2. `check_admission` / `assert_admission` accept `full_window` keyword,
   plumb it through, and stamp it on `AdmissionStatus.full_window`.
3. `catalog.evaluate_admission(..., *, full_window=False)` — the SAME
   override surface for the `ADMISSION_MIN_BARS` derived-CSV site (incl.
   M30), implemented by delegating to `evaluate_rules` with the catalog's
   floor table.
4. Module dicts `MIN_BARS` / `ADMISSION_MIN_BARS` BYTE-IDENTICAL (pinned
   by tests) — engine defaults for live/paper lanes unchanged.
5. Docstrings on both sites document the tradeoff: bar counts are a cheap
   proxy for depth of time; the cap existed to keep production walks off
   statistically thin windows; experiments bypass the proxy explicitly to
   separate sampling bias from regime shift, but keep the honest 12-month
   time floor.

Engine/runner/config wiring is zero-touch (allowed-files manifest:
`data_admission.py`, `catalog.py`, `tests/unit/test_data_admission.py`,
`data/bqes2/<card>/**`). End-to-end experiment wiring is a separate
dispatch (M3 ledger will state the window in its conditions record).

## Tests (HR5 targeted only)

`TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest
bash scripts/run_test_scope.sh tests/unit/test_data_admission.py`
→ **23 passed** (see test-output.txt). Coverage: default-path pins
(literals byte-identical; H1 7,999-bar fixture rejected exactly as before;
default reason messages unchanged), override path (admitted at BOTH sites),
time-floor retention (shallow window rejected even unbounded), unknown-TF
fail-closed under override, loud-bypass statement recorded (reasons +
status summary + card id + floor named), M30 coverage (default reject,
override admit, time floor kept; M30 correctly unknown at engine site).

Quality gate: `python3 scripts/builder_quality_gate.py --git-diff
--workspace <worktree>` (run on the committed branch; result in
test-output.txt appendix).

## Verification greps

See verification-grep.txt: both sites' override paths wired, module dicts
unchanged, bypass statement present.
