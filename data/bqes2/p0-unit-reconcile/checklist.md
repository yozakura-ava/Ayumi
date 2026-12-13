# BQES Checklist — P0 2026-12-13 ladder unit reconcile (DELEG-REF: P0-2026-12-13-ladder-unit-reconcile)

Size: ~1.0 SP (single-module fail-closed gate + regression tests). Light pipeline.
Base: main 891700f9ccdfcedd46e0839768fced54774f8292. Worktree: Ayumi-wt/p0-unit-reconcile.

## Incident
Deployed tree made broker reconcile rows serve LOTS (broker_feed_adapter.py:1488)
while persisted ladder_state.json snapshots hold OLD RAW units — mixed per-snapshot.
Startup reconcile compared values with NO unit provenance:
77.0 vs 0.77 → false 'external close'; pending slice 25.0 vs live 0.5 → false
slice 'CONFIRMED' (wrong SL amends).

## Plan → done
- [x] Volume unit provenance on LadderState (`volume_unit`, default None).
- [x] register() marks 'lots' (feed is lots-proven at registration).
- [x] snapshot() persists 'volume_unit' per snapshot.
- [x] restore(): only explicit 'lots' marker proves the unit; legacy → None.
- [x] reconcile_volumes() fail-closed gate BEFORE any comparison:
      live<=0 drop kept (unit-independent, position gone = proven);
      unproven + EQUAL values → proven identity, adopt 'lots', green;
      unproven + DIFFER → keep pending, ONE typed WARNING (deduped),
      no external-close drop, no fired-rung attribution, no slice
      confirm, no volume sync; marked-lots path unchanged.
- [x] Regression tests tests/test_ladder_reconcile_unit_units.py —
      incident shapes (a) 77.0 vs 0.77 no-drop, (b) 25.0/0.5 no-confirm,
      (c) Friday equal-shape green + identity adoption, (d) marked 0.77/0.77
      green, (e) marked-lots external close still drops; snapshot roundtrip.

## Verification (real output)
- `python3 -m py_compile src/forex_bot/adapters/ctrader/ladder.py` → OK
- run_test_scope.sh tests/test_ladder_reconcile_unit_units.py → **6 passed**
- Adjacent targeted: selfheal_1bd53508 + volume_units_after_restart +
  slice_symbol → 45 passed, 3 failed — IDENTICAL failure set on clean
  main 891700f9 (pre-existing, untouched by this change; verified both).

## Rules honored
Targeted tests only; no live tree/services touched; NOT merged
(orchestrator merges); no protected paths; edits read back post-write.
