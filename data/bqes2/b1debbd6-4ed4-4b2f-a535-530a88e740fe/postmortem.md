# b1debbd6 builder postmortem

- Result: live ladder wire TP now derives from the strategy-owned target; per-position ladder state carries that R target, caps rungs beyond it, and closes the whole remainder when the target coincides with a rung.
- Branch: `build/b1debbd6-owner-target`
- Verification: targeted scope `8 passed` at committed head; no full suite run.
- Guard matrix:
  - G1 `test_guard_target_1r_closes_whole_and_never_arms_step_beyond_target`: defect mutation (use fixed `config.far_tp_r`) red, 1 failed; guard restored green.
  - G2 `test_guard_target_3_5r_arms_both_steps`: defect mutation (use fixed `config.far_tp_r`) red, 1 failed; guard restored green.
  - Mutation command: `/home/ava-agent/projects/Ayumi/.venv/bin/python -m pytest tests/test_ladder_far_tp_owner_target.py -q -p no:cacheprovider` (2 failed, exit 1); source restored with trap.
- Guard-check evidence: the removed guard was the `state.target_r` selection/cap; the red run showed both target ownership and far-TP propagation regressions. Re-run after restoration: `8 passed`.
- Files: `src/forex_bot/adapters/ctrader/forward_test_engine.py`, `src/forex_bot/adapters/ctrader/ladder.py`, `tests/test_ladder_far_tp_owner_target.py`, this evidence directory.
- No broker socket, deploy, merge, or full suite used.

---BUILD-METADATA---
card_id: b1debbd6-4ed4-4b2f-a535-530a88e740fe
build_id: b1debbd6-owner-target-20261214
builder: "tsubaki"
build_date: "2026-12-14"
skills_used: [builder-review-handoff, evidence-at-committed-head]
tools_used: [exec, edit, workboard-tool-api]
models_used: [unknown]
review_rounds: 0
issues_found: {r1: {critical: 0, high: 0, medium: 0, low: 0}}
total_issues: 0
test_status: pass
base_commit: 8eb7909f
build_commit: 21cbb3a4ea5d442f1b9fb41739523eebac38b162
allowed_files: [src/forex_bot/adapters/ctrader/forward_test_engine.py, src/forex_bot/adapters/ctrader/ladder.py, src/forex_bot/adapters/ctrader/broker_feed_adapter.py, tests/test_ladder_far_tp_owner_target.py, tests/test_ladder_reconcile_unit_units.py, data/bqes2/b1debbd6-4ed4-4b2f-a535-530a88e740fe/**]
---END-METADATA---
