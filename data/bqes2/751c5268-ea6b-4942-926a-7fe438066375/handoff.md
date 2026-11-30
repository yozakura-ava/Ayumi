# Handoff — card 751c5268 (flaky-test determinism), branch reina/flaky-test-determinism

## FOLLOW-UP (2026-11-30, PR #19 CI lint-test run 46497082652)

CI failed with exactly 2 problems (5443 passed, everything else green):

### 1. `test_order_event_correlation.py::test_same_intent_timeout_escalates_at_three_and_resolved_wait_resets`
- **Symptom:** AssertionError "expected at least one timeout escalation record" in CI only; the original `caplog.set_level` fix was present but insufficient.
- **Found (capture disabler):** `ForwardTestEngine`/`BlendForwardTestRunner` construction calls `common.logging_config.setup_logging`, which **removes every root-logger handler** (`for h in list(root.handlers): root.removeHandler(h)` — idempotency step). caplog captures through a handler attached to the ROOT logger, so any earlier engine-building test strips caplog's capture path; `caplog.set_level` cannot fix that. (Documented in-repo by `tests/unit/rsi_v2/test_blend_runner_live_emission_hook.py:12-13` and worked around per-test there with private handlers.)
- **Fix (test_order_event_correlation.py, in allowed_files):** attach `caplog.handler` directly to `logging.getLogger("ayumi.broker.broker_feed_adapter")` with try/finally removal, and force `propagate=True` + `level=ERROR` via monkeypatch for the test duration. Assertions unchanged.

### 2. `test_forward_test_engine_init_last_eval.py::test_init_captures_strategy_init_monotonic`
- **Symptom:** repo data-guard ERROR "created: data/trading.db" in CI.
- **Found (actual db-path binder):** `src/forex_bot/data/trading_db.py` binds the path as module attribute `_DB_PATH = Path(os.environ.get("TRADING_DB_PATH", "<repo>/data/trading.db"))` **at import time**; the engine's close path imports `insert_closed_trade` by value (`from data.trading_db import insert_closed_trade`, forward_test_engine.py:5114) and reads the module global at call time via `sqlite3.connect(str(_DB_PATH))`. The per-test pin (env var + monkeypatch on `data.trading_db._DB_PATH`) restored the **repo path** at teardown — a background thread (engine close/timeout path) outliving a test could then create `<repo>/data/trading.db`, and the autouse data-guard blamed whichever innocent test ran next (the init_last_eval test).
- **Fix (tests/conftest.py only, in allowed_files):**
  - conftest import time: force `TRADING_DB_PATH` to a tempdir scratch path before any collection-time import of `data.trading_db`.
  - `_pin_trading_db_path`: sets env + module attr per test as before, but teardown re-points the live module attribute (and env var) to a session **scratch** path instead of restoring the repo default — late background writes can never materialize the repo db. `monkeypatch` is deliberately NOT used for the module attribute (its undo would restore the repo path after the safe re-point).

### Verification (all exit 0, no `data/trading.db` created in the worktree)
- Scoped run via `scripts/run_test_scope.sh`: correlation + init_last_eval + test_trading_db + single_snapshot → **48 passed**.
- Order simulation: single_snapshot + live_roster_blend_attach **before** the whole correlation file → **42 passed**; correlation file **first** then single_snapshot → **37 passed** (escalation tests green both orders).
- Close-seam + classifier files **before** init_last_eval, then test_replay + fill_reconciliation_race → **48 passed**, no repo db.
