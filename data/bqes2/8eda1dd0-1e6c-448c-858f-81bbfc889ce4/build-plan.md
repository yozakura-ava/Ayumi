# Build plan — card 8eda1dd0 (M2 pre-flight: srmr_plus signal dedup/cooldown)

Branch: `build/8eda1dd0-srmr-dedup` (from `origin/main` @ e95dd9b8)
Binding spec: `experiment-resourcing-plan.md` §2 experiment-2 precondition —
"strategy-layer dedup/cooldown implemented (no risk-param change)".

## Scope guard

* Strategy layer only: `src/forex_bot/strategies/srmr_plus.py`.
* NO risk-param changes: SL/TP/lot sizing code paths untouched
  (`hard_cap_sl_pips`, `tp1_rr`, `tp2_rr`, `_MIN_SL_PIPS`, `_build_signal`
  math unchanged — zero diffs inside `_build_signal`).
* NO engine/portfolio-layer changes; live/paper lanes keep default-off =
  zero drift (new config fields default 0 / False, gate writes no state
  when disabled).

## Changes

1. `SRMRPlusConfig` gains opt-in dedup fields (in-file precedent:
   `min_bars_since_extreme_touch` default 0 = disabled):
   * `dedup_cooldown_bars: int = 0` — same-direction repeats suppressed
     until N bars elapsed since the last EMITTED signal; exactly AT the
     boundary passes, one bar inside suppresses.
   * `dedup_suppress_same_day: bool = False` — only the first signal per
     direction per trading day passes.
   Docstrings cite the spec (experiment-resourcing-plan.md §2).
2. Instance state `self._dedup_last_signal: dict[TradeDirection, (date, datetime)]`
   in `__init__` — per-instance by design (re-instantiation resets).
   Keyed on (direction, trading day derived from bar timestamps).
3. Gate methods `_dedup_enabled()` / `_dedup_register_signal()` on
   `SRMRPlusStrategy`: first signal per direction per setup-day always
   passes; same-day repeats suppressed per configured rules; suppressed
   attempts do NOT re-arm the cooldown (state only updated on emit);
   disabled config returns True immediately and writes no state.
4. Wiring at `evaluate()`'s two return paths ONLY (LONG and SHORT
   `_build_signal` call sites): signal constructed first, then gate, then
   return (suppressed → `None`). Default config path: single boolean check,
   no state written, signal object passes through unchanged — behavior
   identical to pre-change.
5. Tests: `TestSrmrPlusSignalDedup` (11 tests) appended to
   `tests/unit/strategies/test_srmr_plus_pip.py`: zero-drift golden pin
   (fixed fixture, default config, golden tuple vs pre-change capture),
   default-emits-every-bar, no-state-written, default==explicitly-disabled,
   cooldown suppression, exact off-by-one boundary (+3 passes / +1,+2
   suppressed, cooldown=3), day-boundary reset (day-2 first passes, day-2
   repeat suppresses), per-direction independence (SHORT passes inside
   LONG cooldown), same-day toggle, re-instantiation reset.

## Verification

* Targeted tests (HR5): `TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest
  bash scripts/run_test_scope.sh tests/unit/strategies/test_srmr_plus_pip.py`
  → 40 passed (29 pre-existing M1 + 11 new), real stdout in `test-output.txt`.
* `python3 -m py_compile` on both changed files (via repo venv).
* `python3 scripts/builder_quality_gate.py --git-diff --workspace <worktree>`
  after commit (see report / verification-grep.txt).
* Grep proof in `verification-grep.txt`: new config fields present,
  suppression check wired on both return paths, risk-param symbols
  untouched (`git diff main...HEAD` shows zero hunks touching
  `hard_cap_sl_pips` / `tp1_rr` / `tp2_rr` / lot-sizing).
