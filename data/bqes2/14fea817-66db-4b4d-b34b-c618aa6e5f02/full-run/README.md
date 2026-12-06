# Full-run evidence — attempt 1 (2026-12-06 18:13Z)

Invocation (the child-C recipe, single sanctioned run):
AYUMI_TEST_HERMETIC=1 TEST_SCOPE_PY_PYTEST=... CPU_GUARD_SCRIPT=... CPU_GUARD_AGENT=reina PYTEST_ADDOPTS="-p no:cacheprovider" bash scripts/run_test_scope.sh --unit --timeout=300 --timeout-method=thread
cpu_guard scope cpuguard-reina-192994.scope (cpu<=2, mem<=6G); 1-min load 1.55 at start (gate <4 passed).

Result: exit 1. Session aborted at ~1% (test #85): tests/unit/adapters/ctrader/test_broker_feed_glue.py::test_feed_default_lot_size_is_logged_loud hung in feed.stop() -> drain_order_events -> ThreadPoolExecutor.submit (trace shows GC-driven __del__ -> close -> stop recursion; _global_shutdown_lock held). pytest-timeout dumped stacks at 300s and stopped the session.

Attribution: file set untouched by this card (broker_feed_adapter.py / test_broker_feed_glue.py are NOT in allowed_files). The test passes in isolation on this branch (targeted run exit 0, one recoverable drain warning). Prior on-host full-run evidence (c4c2fbd0, /var/tmp/c4c2fbd0_full_unit_run2.log) completed to 5887 passed on main; invocation header not captured, so a base-vs-diff control run was NOT possible within the one-run envelope. Diagnosis: pre-existing latent teardown deadlock, nondeterministically triggered (GC/2-CPU-quota timing), outside this card scope.

Disposition: no retry (one sanctioned run, envelope). Handed to phase report for the merge owner (Ava): options are (a) one re-run matching the c4c2fbd0 invocation exactly, or (b) a follow-up card for the glue feed.stop deadlock. Card ACs for the seam + sweep_runner pollution are met by targeted evidence; the full-run 0-failed/0-error AC is NOT met by this run.
