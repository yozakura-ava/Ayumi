# Postmortem — a0f238b6

## BUILD-METADATA
- Card: `a0f238b6-eaa6-44c4-8aa2-6116ab6822cb`
- Builder: `tsubaki`
- Verify-first: `verify-first.md`
- Targeted test: `test-output.txt` — 5 passed
- Fix: persisted full-coverage absence read count; first read suspends tick drive, second drops state; present resets.

## Result
The restored pending rung no longer retries between absence reads or after terminalization. The AC3 transient-present behavior remains covered.

---BUILD-METADATA---
card_id: a0f238b6-eaa6-44c4-8aa2-6116ab6822cb
build_id: postdeploy-a0f238b6
builder: tsubaki
build_date: 2026-12-14
allowed_files:
  - src/forex_bot/adapters/ctrader/ladder.py
  - tests/test_ladder_gone_position_not_retried.py
commit: WORKTREE
tests: 5 passed (targeted scope)
verification: targeted pytest via scripts/run_test_scope.sh
---END-METADATA---
