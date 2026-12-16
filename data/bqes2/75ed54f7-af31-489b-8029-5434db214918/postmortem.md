# Postmortem — card 75ed54f7-af31-489b-8029-5434db214918 (read-opt take_profit_1)

Builder: tsubaki (Ayumi build lane).
Branch: `build/75ed54f7-readopt-tp1` (fresh worktree of main at `5cc55635`),
worktree `/home/ava-agent/projects/Ayumi/wt/75ed54f7-readopt-tp1`.

## What was built

The ladder gate crashed with `AttributeError` on every position adopted
through the periodic READ-OPT sweep: that path built a signal-like namespace
WITHOUT `take_profit_1`, while two code sites dereferenced
`signal.take_profit_1` directly. The crash was swallowed into a generic
`gate_error` DEFERRED, so it ran silently for ~2 h across both live
demo-roster slots (positions 311099007 / 311099000, 2026-12-16).

Three changes, all in `src/forex_bot/adapters/ctrader/forward_test_engine.py`:

1. **The read-opt namespace now ALWAYS carries `take_profit_1`**
   (`_periodic_readopt_ladder_positions`, ~L3308): the row's broker TP
   (`row.get("take_profit")` — the same value the branch already passed as
   `gate_snapshot_tp`) is carried as `take_profit_1`, exactly as the rehydrate
   branch does. The field EXISTS on every namespace; its value may be `None`
   when the row carries no TP.
2. **Both dereference sites are attribute-safe**:
   - the gate (`_evaluate_ladder_gate`, ~L2887) reads
     `getattr(signal, "take_profit_1", None)`;
   - the registration seam (`_register_ladder_position_live`, ~L3062)
     derives `target_r` from `getattr(signal, "take_profit_1", None)` and
     degrades to `None` (the ladder default) instead of raising.
3. **The failure is now loud and specific, never a generic `gate_error`**:
   a signal-like namespace WITHOUT the field returns
   `(False, "take_profit_1_missing", None, 0)` with a WARNING naming the
   field; an unreadable (non-numeric) value returns
   `(False, "take_profit_1_invalid", None, 0)`. Both are DEFERRED.

## Fail-closed semantics — unchanged (AC2)

Every new outcome is a DEFERRED, never a GRANTED:

| case | before | after |
|---|---|---|
| namespace without `take_profit_1` | `AttributeError` → swallowed → `gate_error` DEFERRED, position NOT registered | `take_profit_1_missing` DEFERRED, position tracked (not managed) |
| namespace with `take_profit_1=None` | far_tp_r fallback (unchanged) | far_tp_r fallback (unchanged) |
| read-opt row WITH a TP | crash → `gate_error`, not registered | DEFERRED `e1_unknown_rehydrate` (streak 1), tracked, not managed |
| read-opt row WITHOUT a TP | crash → `gate_error`, not registered | DEFERRED `e2_unknown`, tracked, not managed |

Nothing grants without evidence: the read-opt path has no wire TP (E1
unknown) and therefore stays DEFERRED; promotion still needs two clean
broker-truth E2 reads, exactly as before.

## Verification (real output)

New test — `TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest
CPU_GUARD_NO_CGROUP=1 bash scripts/run_test_scope.sh
tests/unit/adapters/ctrader/test_ladder_readopt_take_profit.py`:

```
collected 9 items
tests/unit/adapters/ctrader/test_ladder_readopt_take_profit.py ......... [100%]
============================== 9 passed in 3.06s ===============================
```

The same file on a PRE-FIX base worktree (main at `43a8a5c9`, my test file
copied in, engine unmodified) — the defect reproduced, and the two
rehydrate-unchanged tests still passed:

```
7 failed, 2 passed in 2.81s
FAILED ...::TestReadoptNamespace::test_namespace_always_carries_take_profit_1
FAILED ...::TestReadoptNamespace::test_namespace_carries_none_when_the_row_has_no_tp
FAILED ...::TestReadoptOutcome::test_readopt_registers_deferred_without_gate_error
FAILED ...::TestReadoptOutcome::test_readopt_carries_the_row_tp_into_target_r
FAILED ...::TestReadoptOutcome::test_readopt_without_tp_is_deferred_not_granted
FAILED ...::TestMissingField::test_missing_field_is_deferred_and_names_the_field
FAILED ...::TestMissingField::test_missing_field_never_grants
```
with the live traceback:
`AttributeError: 'types.SimpleNamespace' object has no attribute 'take_profit_1'`
and `reason=gate_error`.

Neighbour suites (scoped, one file per run):

```
test_ladder_live_registration.py          13 passed
test_ladder_readopt_untracked.py           9 passed
test_ladder_state_machine.py              26 passed
test_ladder_amend_gate_df80b01b.py         5 passed
test_far_tp_prearm_gate_8244b118.py       13 passed
test_ladder_amend_wrong_side_backoff.py   13 passed
test_far_tp_gate_1e954c2e.py               5 failed, 14 passed   ← PRE-EXISTING on main
test_ladder_executors.py                   4 failed, 29 passed   ← PRE-EXISTING on main
```

Both failing suites were run on the PRE-FIX base worktree at main
(`43a8a5c9`) and fail with the IDENTICAL test IDs and the identical counts
(5 failed / 14 passed and 4 failed / 29 passed) — they are pre-existing main
failures (the far-TP-gate TP/RR semantics dispute), untouched by this card.
This card's files are not among them.

## Files touched

- `src/forex_bot/adapters/ctrader/forward_test_engine.py` (+51/-4: read-opt
  namespace carries `take_profit_1`; gate + seam read it defensively; two
  new explicit DEFERRED reasons)
- `tests/unit/adapters/ctrader/test_ladder_readopt_take_profit.py` (new, 9
  tests)
- `data/bqes2/75ed54f7-af31-489b-8029-5434db214918/` (this BQES2 tree)

## Notes / deviations

- **No deploy.** The deployed tree `/home/ava-agent/services/ayumi-engine`
  (commit `448cf37`) carries the IDENTICAL defect and still needs this fix;
  deploying is Craig-gated — NOT done here.
- The read-opt branch's namespace now carries the row's broker TP, so the
  ladder's `target_r` for a re-adopted position is that TP's R (the rehydrate
  branch's semantics) instead of the variant `far_tp_r`. This matches card
  1e954c2e's "preserve the strategy's live TP as state.target_r".
- New gate reasons `take_profit_1_missing` / `take_profit_1_invalid` join
  the existing reason set (`sl_missing`, `e1_unknown`,
  `e1_unknown_rehydrate`, `e2_unknown`, `e2_unknown_placeholder`,
  `e2_mismatch`, `gate_error`).

## Handoff

Merge, review dispatch (Rin) and the card status beyond this handoff are
owned by the orchestrator. Worktree left clean at the build commit on
`build/75ed54f7-readopt-tp1`.
