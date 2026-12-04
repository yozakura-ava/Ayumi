# Postmortem — card 1e954c2e-a69b-4c15-9704-a23835efdba8 (far-TP gate A, r2)

Builder: tsubaki (build lane subagent, r2 re-dispatch with corrected manifest).
Branch: `tsubaki/far-tp-gate-a` (base f332dcbf), build commit `2a76c0099677c635e455d712b38d4b8bb82d872c`.

## What was built

Per-trade E1+E2+E3 far-TP evidence gate (Option A of the Craig-APPROVED design
`ayumi-far-tp-reachability-evidence-design.md`) before the ladder may manage a
position:

1. **LadderState.ladder_managed flag** (`ladder.py`): default True (pre-gate
   register()/snapshot compat). False = fail-closed DEFERRED — tracked, but the
   tick drive skips the rung/SL-amend machinery entirely.
2. **Fail-closed tick enforcement + E2 recheck** (`ladder.py`): a DEFERRED
   position is rechecked against broker truth at most once per 5 s window
   (amortized; the read is a blocking reconcile IPC). Promotion needs TWO
   consecutive clean E2 reads (row present, symbol resolved, broker TP within
   0.5×risk_dist of far_tp) → `ladder gate: GRANTED pid=...`; any unknown /
   mismatch read resets the streak — a single transient empty read never
   promotes.
3. **Registration gate at BOTH R2 seams** (`forward_test_engine.py`):
   - live-fill (~L3506 inline, ~L3546 amend-fallback, ~L4446 late-fill via
     `_register_ladder_position_live`, new `wire_tp=` kwarg = E1 evidence, the
     same value card 87a0d80a records in the ledger fill row `tp_price`);
   - rehydrate (~L2414 `_rehydrate_startup_positions`): no wire evidence exists
     for a pre-restart fill → registers DEFERRED; a clean snapshot TP seeds the
     recheck streak at 1/2 so ONE clean live read promotes.
   Fail → loud `ladder gate: DEFERRED pid=... reason=...` with reason ∈
   {sl_missing, e1_unknown, e1_unknown_rehydrate, e2_unknown,
   e2_unknown_placeholder, e2_mismatch, gate_error}. SYMBOL_<id> placeholder
   rows (a1407a58) = E2-unknown; Option B per-symbol gate stays PAPER-ONLY.
   Existing `reconcile_positions` IPC only — no new broker surface.
4. **Persistence**: snapshot/restore carry `ladder_managed` +
   `gate_e2_clean_reads` (old snapshots default managed=True, streak 0).
5. **L1 certification counter linkage** (card 5845f164): terminal close
   verdicts and terminal_close telemetry now carry `gate_granted`, so the
   counter counts only gate-GRANTED closes.

## Verification (real output tails)

R1 matrix — `TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest
CPU_GUARD_SCRIPT=.../cpu_guard.sh CPU_GUARD_NO_CGROUP=1 bash scripts/run_test_scope.sh
tests/unit/adapters/ctrader/test_far_tp_gate_1e954c2e.py`:

```
tests/unit/adapters/ctrader/test_far_tp_gate_1e954c2e.py ............... [ 78%]
....                                                                     [100%]
======================= 19 passed, 11 warnings in 3.09s ========================
```

Covers: granted / deferred-E2-unknown (empty read) / deferred-SL-missing /
placeholder-row / e1-missing / e2-mismatch / single-empty-read-no-promote /
two-reads-promote (+ same-tick rung drive after promotion) / rehydrate-branch
(streak seed + one-read promotion; stale snapshot TP stays 0) / fail-closed
tick enforcement / recheck amortization (one IPC per window) / mismatch reset /
snapshot-restore / gate_granted attribution / recorded raw-string IPC shape
through the REAL BrokerSpotFeed class.

Neighbor suites (no regression):

```
test_ladder_state_machine.py test_ladder_live_registration.py
test_ladder_executors.py test_ladder_amend_gate_df80b01b.py
test_ladder_amend_wrong_side_backoff.py
======================== 90 passed, 7 warnings in 8.07s ========================
test_broker_feed_glue.py test_preflight_seed.py test_fill_reconciliation_race.py
================== 45 passed, 25 warnings in 96.36s (0:01:36) ==================
```

Manifest check: `git diff --name-status f332dcbf..2a76c009` = exactly the
corrected allowed_files (engine, ladder, new test file). The 31 pre-existing
main-branch lint-test failures (blend_unit_mix, broker_feed_close_seam, ...)
are untouched — none of the touched files appear among them.

## Files touched

- `src/forex_bot/adapters/ctrader/ladder.py` (+~150: flag, recheck, snapshot/restore, gate_granted)
- `src/forex_bot/adapters/ctrader/forward_test_engine.py` (+~190: `_evaluate_ladder_gate`, seam wiring ×4 call sites, `_gate_row_reader`)
- `tests/unit/adapters/ctrader/test_far_tp_gate_1e954c2e.py` (new, 19 tests)

## Deviations / notes

- **E1 evidence source**: the design names "dispatch log + ledger fill row
  tp_price". Both are produced from the SAME wire value threaded at the
  dispatch seams, so the gate evaluates that wire TP directly (87a0d80a
  threading already guarantees the fill row records it). No new read API on
  the blend runner was added — noted for Rin review.
- **Registration-time E2 read is one blocking reconcile IPC** on the dispatch
  path — same blocking IPC class `new_order` already uses; sanctioned by the
  approved design ("no new IPC surface"). Per-tick rechecks are amortized to
  one read per deferred position per 5 s.
- **Executors-disabled mode**: with `ladder_executors_enabled=false` the gate
  row reader is None → every live registration is DEFERRED. Harmless: no
  executors means nothing drives; classification-only behavior is unchanged.
- r1 `needs_re_spec` (manifest paths `src/forex_bot/ladder/**` nonexistent)
  confirmed and superseded by the corrected manifest; no other r1 findings.

## Handoff

Merge, review dispatch (Rin) and card status beyond this handoff are owned by
the orchestrator (Reina). Worktree `/home/ava-agent/projects/wt/far-tp-gate-a`
left clean at `2a76c009` on `tsubaki/far-tp-gate-a`.
