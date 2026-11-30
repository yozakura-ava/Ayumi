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

## FOLLOW-UP-2 (2026-11-30, PR #19 CI lint-test run 46501199426, job 142139784732, tip a45dbfd6)

1 failed + 2 errors, all interactions with the follow-up fixes. Escalation and
trading.db data-guard issues from FOLLOW-UP are gone.

### 1. `tests/unit/rsi_v2/test_replay.py::test_env_fingerprint_is_whitelisted_and_hash_stable` (FAILED)
- **Symptom:** `'AWS' not in json.dumps(fp1).upper()` failed on the CI runner.
- **Mechanism:** the fingerprint includes a `platform` VALUE (`platform.platform()`);
  on AWS CI hardware that kernel string legitimately contains 'AWS'
  (`Linux-...0.0-1018-AWS-X86_64-WITH-GLIBC2.43`). The product contract is about
  ENV KEYS (no AWS_* credential key in the fingerprint key set), not VALUE substrings.
- **Fix (test file only):** assertion tightened to KEY-level checks — no fingerprint
  KEY contains 'AWS'; PATH key exclusion kept. Added a value-level simulation
  (monkeypatch `replay.platform.platform` to the AWS kernel string) proving the
  VALUE may contain 'AWS' while the KEY set stays clean. **This is a correctness
  fix of an over-broad string assertion, NOT a weakening of the credential-leak
  contract** — the key-level checks still reject any AWS_* credential key
  (explicit delenv of AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY kept).

### 2+3. `tests/unit/test_signal_stats_cwd_hardening.py` (2 ERRORs: `cwd deleted`, `trading_db_scratch` numbered-dir exhaustion)
- **Mechanism (verified by reading conftest, not guessed):** the autouse
  `_pin_trading_db_path` teardown called `tmp_path_factory.mktemp("trading_db_scratch")`
  per test. pytest's `make_numbered_dir` performs cwd-dependent path resolution and
  enumerates basetemp (`/tmp/pytest-of-runner/pytest-0`). The cwd-hardening tests
  deliberately delete/break cwd and exercise basetemp churn, so that teardown mktemp
  raised (FileNotFoundError 'cwd deleted', then numbered-dir exhaustion after 20 tries),
  erroring the teardown and cascading into neighbouring tests. NOT an actual
  trading.db restore problem — the restore-only cwd/env fixture itself was fine.
- **Fix (tests/conftest.py only, in allowed_files):** session scratch is now created
  ONCE at conftest import time via `tempfile.mkdtemp(prefix="ayumi-test-trading-db-")`
  under the SYSTEM temp root — never under pytest basetemp; teardown is pure
  assignment of env var + module attr (cannot fail); nothing is ever rmtree'd by us;
  scratch creation cannot fail inside a test teardown.

### Verification (all exit 0, repo data/ untouched, git clean before push)
- run_test_scope.sh scoped: test_replay.py → 7 passed; test_order_event_correlation.py → 23 passed.
- test_signal_stats_cwd_hardening.py ALONE → 3 passed; together with engine-building
  test_blend_runner_caller_contract.py → 8 passed; together with test_replay +
  test_order_event_correlation → 33 passed.
- Scratch dirs observed at /tmp/ayumi-test-trading-db-* (system temp root, outside pytest-of-runner).
