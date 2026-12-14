# b1debbd6 builder postmortem — rework round 2

- Result: startup rehydration now carries the broker/strategy TP into `state.target_r`; normalization uses that stored target and defers when it is absent. Lost-close reconcile amendments use the stored target, never the variant's fixed far target.
- Branch: `build/b1debbd6-owner-target`
- Verification: targeted scope `10 passed` at committed implementation head; no full suite run.
- Guard matrix:
  - G1/G2 existing owner-target guards remain green.
  - G3 `test_startup_normalization_uses_stored_target_not_variant_default`: defect mutation (normalization uses `controller.config.far_tp_r`) red; restored green.
  - G4 `test_reconcile_amend_tp_is_capped_at_stored_target`: defect mutation (reconcile amend uses `self.config.far_tp_r`) red; restored green.
  - Mutation command: `/home/ava-agent/projects/Ayumi/.venv/bin/python -m pytest tests/test_ladder_far_tp_owner_target.py tests/test_ladder_reconcile_unit_units.py -q -p no:cacheprovider` — `2 failed, 8 passed`, exit 1; source restored with trap.
- Guard-check evidence: G3 caught startup TP relocation to 5R; G4 caught pending reconcile amendment at 3R instead of stored 1R. Restored run: `10 passed`.
- Files: `src/forex_bot/adapters/ctrader/forward_test_engine.py`, `src/forex_bot/adapters/ctrader/ladder.py`, `tests/test_ladder_far_tp_owner_target.py`, `tests/test_ladder_reconcile_unit_units.py`, this evidence file.
- No broker socket, deploy, merge, or full suite used.

---BUILD-METADATA---
card_id: b1debbd6-4ed4-4b2f-a535-530a88e740fe
build_id: b1debbd6-owner-target-rework2-20261214
builder: "tsubaki"
build_date: "2026-12-14"
skills_used: [builder-review-handoff, evidence-at-committed-head, prescribed-test-defects]
tools_used: [exec, edit, workboard-tool-api]
models_used: [unknown]
review_rounds: 1
issues_found: {r1: {critical: 0, high: 2, medium: 1, low: 0}}
total_issues: 3
test_status: pass
base_commit: 55bfb025f02731a7aac5f42ef111b415fe5efc66
build_commit: 55bfb025f02731a7aac5f42ef111b415fe5efc66
allowed_files: [src/forex_bot/adapters/ctrader/forward_test_engine.py, src/forex_bot/adapters/ctrader/ladder.py, src/forex_bot/adapters/ctrader/broker_feed_adapter.py, tests/test_ladder_far_tp_owner_target.py, tests/test_ladder_reconcile_unit_units.py, data/bqes2/b1debbd6-4ed4-4b2f-a535-530a88e740fe/**]
---END-METADATA---
