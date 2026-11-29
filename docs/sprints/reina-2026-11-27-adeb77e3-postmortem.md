# Postmortem — card adeb77e3: dual-account broker (one session per ACCOUNT, concurrent ACCT_SLOT_A + ACCT_SLOT_C)

**Date:** 2026-11-27 · **Card:** adeb77e3-d5e4-4f79-b187-5c8cd496753e ([BUILD][AYUMI][FTMO], owner ruling 2026-11-27 14:41Z: dual operation over single-account swap)
**Orchestrator:** reina (fresh session per card) · **Builder:** tsubaki (r1 + rework) · **Reviewer:** rin (r1 REWORK → r2 APPROVE_WITH_NOTES)
**Merge:** /home/<user>/projects/Ayumi main `cbdac745` (--no-ff from build/adeb77e3-dual-account-broker, base `315d198e`)
**Deploy:** NOT in this card — supervised window with Owner pending (positions-safe preflight per runbook §Dual-account operation)

---BUILD-METADATA---
card_id: adeb77e3-d5e4-4f79-b187-5c8cd496753e
skills_used: [pre-build-checklist, workboard-build-verification, workboard-bqes-closeout]
tools_used: [sessions_spawn, workboard_claim, workboard_comment, workboard_proof, exec, edit, write]
models_used: [zai/glm-5.3-flash]
build_commit: ba30e265ab5997aaef2c093c0e954de5417fc745
merge_commit: cbdac74514465af4d22ca9efab91e228359e903a
base_commit: 315d198ea7b79775f91121e6edb955d49f37e448
allowed_files: [src/forex_bot/ctrader_broker/config.py, src/forex_bot/ctrader_broker/service.py, src/forex_bot/ctrader_broker/session_owner.py, src/forex_bot/ctrader_broker/ipc.py, src/forex_bot/ctrader_broker/feed_hub.py, src/forex_bot/ctrader_broker/client.py, src/forex_bot/ctrader_broker/protocol.py, src/forex_bot/ctrader_broker/ownership.py, scripts/ftmo_broker_validation.py, docs/runbooks/ctrader-broker-runbook.md, tests/unit/ctrader_broker/test_dual_account.py, tests/unit/ctrader_broker/test_session_owner.py, tests/unit/ctrader_broker/test_emit_tick_json_safe.py, tests/test_ftmo_broker_validation.py, data/build-checklists/adeb77e3-d5e4-4f79-b187-5c8cd496753e-build.json]
models_note: builder tsubaki + reviewer rin + orchestrator reina (single-model lane)
review_rounds: 2
issues_found: {r1: {critical: 0, high: 0, medium: 1, low: 3}, r2: {critical: 0, high: 0, medium: 0, low: 0}}
total_issues: 4
test_status: pass
time_started: "2026-11-27T14:43:00+00:00"
time_completed: "2026-11-27T15:39:00+00:00"
integration_points_touched: 6
verified_by: "rin (r1 REWORK 1M/3L -> rework 8cd1f651 -> r2 APPROVE_WITH_NOTES 0 MEDIUM+, artifacts data/bqes2/adeb77e3-d5e4-4f79-b187-5c8cd496753e/rin-verdict-r1.md + rin-verdict-r2.md; merge-relay clearance build_sha ba30e265)"
---END-METADATA---

## Post-mortem:

The dual-account evolution shipped as six commits across one builder lane (19100ade config+registry, f4081ffb dual-owner loop+IPC, cc2b3a2e ftmo gate, c57df9db runbook, 8cd1f651 rin-r1 rework, ba30e265 verdict artifacts) merged --no-ff as cbdac745. Key shipped surfaces: per-account registry + KEY=value store parser (src/forex_bot/ctrader_broker/config.py:120-260), full-binding shared-token warning at composition root (src/forex_bot/ctrader_broker/service.py:149), aggregate per-account IPC dispatcher (src/forex_bot/ctrader_broker/service.py:662-719), role-dependent halt (src/forex_bot/ctrader_broker/session_owner.py:_halt), account-scoped feed hub with (account_id, order_id) route keying (src/forex_bot/ctrader_broker/feed_hub.py:45-93), RULE #1 gate naming all held accounts (scripts/ftmo_broker_validation.py:619-660). Evidence: tests/unit/ctrader_broker/test_dual_account.py 34+ production-shape tests; independent scoped run at HEAD 5 failed / 206 passed with the 5 identical to pristine base 315d198e (zero new reds); rin independent 14-file run 5 failed / 272 passed.

**What would have caught this at checklist stage:**

- Rin r1 M1 (shared-token warning dead code for the primary-extra pair) would have been caught by a checklist api_interface_verification assertion pinning the WARNING to the PRODUCTION composition root (`build_components` call shape over ALL bindings, primary+extra) instead of accepting any `warn_shared_tokens` call-site — the original checklist verified the function existed, not that production reached it. Concretely: an assertion like "grep -n 'warn_shared_tokens(components.account_bindings' src/forex_bot/ctrader_broker/service.py" plus the production-shape regression test now at test_build_components_warns_shared_token_primary_extra.
- Rin r1 L3 (tautological `or True` assertion) would have been caught by a checklist test_plan requirement that every new test file list real asserted properties per test name (the checklist said "real assertions" but did not require the builder to paste per-test assertion bodies in the completion report).
- Rin r1 L1/L2 (overstated byte-identical rollback claim; preflight missing the second held account) would have been caught by checklist edge_cases that name the exact rollback payload delta (additive role/halted/halted_reason keys) and require the positions-safe preflight to enumerate accounts from `status.accounts_held` rather than assuming the single primary account — both now codified in the runbook's rollback and preflight sections.

**Residual risk (honest):** real dual bring-up has never run against the live wire — the daemon's per-account dial/auth path is adapter-identical to today's primary path but unverified on two concurrent TCP sessions; the supervised deploy window with Owner (positions-safe preflight, both-accounts `connected` verification) is the designed catch for that class. Known-red carryover: 5 pre-existing `test_order_event_correlation.py` failures (ForwardTestEngine._config at forward_test_engine.py:2979; 4x AttributeError + 1x TypeError) tracked on DEBT card e4ef2c92-eb17-4241-b1d5-6500aa7e624d — unchanged by this card, proven identical at base 315d198e.
