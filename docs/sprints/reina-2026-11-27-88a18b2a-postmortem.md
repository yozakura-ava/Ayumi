# Postmortem — card 88a18b2a: ftmo_broker_validation live-path fix (await on sync feed.start())

**Date:** 2026-11-27 · **Card:** 88a18b2a-49d2-49cf-a09b-ae77b79962b7 ([DEBT][AYUMI][FTMO], found live in the supervised dual-account window ~17:47Z)
**Orchestrator:** reina (fresh session per card; single-card execution) · **Builder:** reina (same session, dedicated worktree lane) · **Reviewer:** rin (r1 APPROVE_WITH_NOTES)
**Merge:** /home/<user>/projects/Ayumi main `174823c2` (--no-ff from build/88a18b2a-awaitfix, base `5a6c9e4e`)
**Deploy:** NOT in this card — services/ayumi-engine is LIVE and orchestrator-owned; the fix rides the next owner-gated deploy. This card makes the script RUNNABLE live so the moment the FTMO account question resolves (token covers 46877859+ACCT_SLOT_A, not ACCT_SLOT_C), the validation fires.

---BUILD-METADATA---
card_id: 88a18b2a-49d2-49cf-a09b-ae77b79962b7
skills_used: [pre-build-checklist, workboard-verdict-relay, merge-sweep-targeting, workboard-bqes-closeout, dispatch-envelope-validator-contract]
tools_used: [sessions_spawn, workboard_claim, workboard_comment, workboard_read, exec, edit, write]
models_used: [zai/glm-5.3-flash]
build_commit: e9cd34acf16c44ba04b0dacbe5756bb48dad39cb
merge_commit: 174823c2b2bb4f608aa9aa6dfe4f0676483be70f
base_commit: 5a6c9e4e93b167f432d96d9eac61a31ca5a2b9d5
allowed_files: [scripts/ftmo_broker_validation.py, tests/test_ftmo_broker_validation.py, data/bqes2/88a18b2a-49d2-49cf-a09b-ae77b79962b7/rin-verdict-r1.md, docs/sprints/reina-2026-11-27-88a18b2a-postmortem.md]
models_note: builder/reina + reviewer rin + orchestrator reina (single-model lane, one session)
review_rounds: 1
issues_found: {r1: {critical: 0, high: 0, medium: 0, low: 1}}
total_issues: 1
test_status: pass
time_started: "2026-11-27T17:52:00+00:00"
time_completed: "2026-11-27T18:20:00+00:00"
integration_points_touched: 2
verified_by: "rin (r1 APPROVE_WITH_NOTES 0C/0H/0M/1L at f6b31eca, artifact data/bqes2/88a18b2a-49d2-49cf-a09b-ae77b79962b7/rin-verdict-r1.md; LOW-1 class re-parenting closed by e9cd34ac, targeted 89 passed post-fix; merge 174823c2)"
---END-METADATA---

## Post-mortem:

One-line contract fix plus the test flip that actually pins it, shipped as two commits on one lane (f6b31eca fix+flip+regression tests, e9cd34ac rin-r1 LOW-1 cosmetic re-parent) merged --no-ff as 174823c2. Shipped surfaces: FTMOBrokerSession.connect() now calls start() per the feed's real sync contract (scripts/ftmo_broker_validation.py:774 — the bool return feeds the existing ConnectionError gate; the awaiting form crashed EVERY live run with TypeError 'bool' object can't be awaited AFTER the auth verdict, masking success and failure alike), the TestSessionRiskAuthorityWiring stub flipped from `async def start` to the real sync contract (tests/test_ftmo_broker_validation.py:775 — the stub had ENSHRINED the buggy assumption, which is how the bug escaped 0f35965c's green 87-test run), and a new TestSessionConnectSyncStartContract class (tests/test_ftmo_broker_validation.py:890) driving asyncio.run(connect()) against mock feeds with sync start(): True-path completes with exactly-once start + RiskAuthority wiring, False-path raises ConnectionError('...FTMO demo server'), and any reintroduced await fails all 3 connect-path tests with the production TypeError by construction. Evidence: red-side proof — with the await restored, exactly the 3 connect-path tests fail with TypeError at scripts/ftmo_broker_validation.py:774; green — targeted scope tests/test_ftmo_broker_validation.py + tests/unit/ctrader/test_spot_feed_validation_seams.py 89 passed at branch tip AND re-run fresh in a new worktree at the merge commit 174823c2 (89 passed in 7.57s); builder_quality_gate PASS (6/6 builder, 9/9 rin scoped — flag-shape difference, both all-green, no bypass); validate_live_seams real-class audit OK (start sync: True); Rin independently re-ran the scope and QG (artifact rin-verdict-r1.md). validate_live_seams itself needed no change — it hasattr-audits seam NAMES only, and the real feed class always had sync start.

**What would have caught this at checklist stage:**

- The escape vector was contract drift between a wrapper and its dependency, with a test suite that mirrored the wrapper's wrong assumption instead of the dependency's real signature. A 0f35965c checklist api_verification assertion pinning "stub mirrors the REAL feed contract" (`inspect.iscoroutinefunction(OpenApiSpotFeed.start) is False` checked in the seam test, not assumed) would have surfaced the async stub vs sync reality on round 0 — the same assertion now lives in the verdict artifact and the flipped stub for future validation-script cards.
- The connect path itself had no direct coverage at 0f35965c: its tests audited seam NAMES (hasattr) and wired RiskAuthority, but never drove connect() against a feed whose start() matched production. A checklist test_plan line asserting "connect() exercised end-to-end against a mock feed obeying the REAL start() contract" would have forced the asyncio.run regression test a card earlier; this card's test_plan made it mandatory and it is now permanent coverage.
- Rin r1 LOW-1 (class inserted mid-body silently re-parenting 4 tests) was organizational only; the AST-membership check used to close it (`ast.parse` → per-class test lists) is the cheap mechanical check a checklist edge_case could have required for any new test class inserted into an existing file.

**Residual risk (honest):** the live dial path remains proven against mocks only — by design, since the FTMO account question (46877859+ACCT_SLOT_A vs ACCT_SLOT_C) is still open and the supervised window is the designed catch. The fix is account-independent: connect() now reaches the real start() call, so the next live run dies only on real auth/connect outcomes, never on the wrapper's own TypeError. Known-red carryover: none introduced; the 5 pre-existing test_order_event_correlation.py reds (DEBT card e4ef2c92) are untouched (file not in allowed_files, not executed). services/ayumi-engine (LIVE) still runs the pre-fix tree until the orchestrator's next deploy — the window run must either deploy first or run from a post-merge checkout.
