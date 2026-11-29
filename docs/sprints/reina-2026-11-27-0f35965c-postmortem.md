# Postmortem — card 0f35965c: validation-path adapter seams (get_last_price + send_market_order, pre-cutover)

**Date:** 2026-11-27 · **Card:** 0f35965c-9322-4026-894f-38e6ea7a0e31 ([BUILD][AYUMI][FTMO], wake from card 25030c8e live-wiring refusal)
**Orchestrator:** reina (fresh session per card; single-card execution) · **Builder:** reina (same session, worktree lane) · **Reviewer:** rin (r1 APPROVE_WITH_NOTES)
**Merge:** /home/<user>/projects/Ayumi main `76ee15c7` (--no-ff from build/0f35965c-ftmo-seams, base `dcff594e`)
**Deploy:** NOT in this card — the live price+order round-trip receipt lands at the supervised cutover window with Owner (dual-account deploy, separate scope); this card proves the path in mock-only tests and unblocks the shape-A window run.

---BUILD-METADATA---
card_id: 0f35965c-9322-4026-894f-38e6ea7a0e31
skills_used: [pre-build-checklist, workboard-verdict-relay, merge-sweep-targeting, workboard-bqes-closeout]
tools_used: [sessions_spawn, workboard_claim, workboard_comment, exec, edit, write]
models_used: [zai/glm-5.3-flash]
build_commit: efd8bc50f70f23fb7a55e5470fe638a1eb08a02b
merge_commit: 76ee15c7d05639162689d94b55d4e0124dfc1f14
base_commit: dcff594ecf0fe15d2ecf8339a72ddc4f2be793fd
allowed_files: [src/forex_bot/adapters/ctrader/open_api_spot_feed.py, scripts/ftmo_broker_validation.py, tests/unit/ctrader/test_spot_feed_validation_seams.py, tests/test_ftmo_broker_validation.py, docs/runbooks/ctrader-broker-runbook.md, data/bqes2/0f35965c-9322-4026-894f-38e6ea7a0e31/rin-verdict-r1.md]
models_note: builder/reina + reviewer rin + orchestrator reina (single-model lane, one session)
review_rounds: 1
issues_found: {r1: {critical: 0, high: 0, medium: 0, low: 1}}
total_issues: 1
test_status: pass
time_started: "2026-11-27T15:42:00+00:00"
time_completed: "2026-11-27T16:02:00+00:00"
integration_points_touched: 4
verified_by: "rin (r1 APPROVE_WITH_NOTES 0C/0H/0M/1L at efd8bc50, artifact data/bqes2/0f35965c-9322-4026-894f-38e6ea7a0e31/rin-verdict-r1.md; L1 closed by 80ece9d4, targeted 87 passed post-fix; merge 76ee15c7)"
---END-METADATA---

## Post-mortem:

The card shipped as two commits on one lane (efd8bc50 seams+script+tests+runbook, 80ece9d4 rin-r1 L1 polish + verdict artifact) merged --no-ff as 76ee15c7. Shipped surfaces: get_last_price tick-cache seam (src/forex_bot/adapters/ctrader/open_api_spot_feed.py:1248), send_market_order fail-closed gate chain — strict arg shape -> 0.01-lot micro cap -> injected RiskAuthority (exception=refusal) -> send_order(lots) delegation inheriting P5A + terminal correlation (src/forex_bot/adapters/ctrader/open_api_spot_feed.py:1734-1862), bounded seam journal (open_api_spot_feed.py:1716), script LOTS-direct call + real ame_risk.RiskAuthority wiring with budget-mode trades-cap retirement (scripts/ftmo_broker_validation.py:779-801, retired MAX_TRADES_PER_DAY=4 per card 455dac59 so a 100-order run is not refused), validate_live_seams FLIP to pass against the real feed class (scripts/ftmo_broker_validation.py:668 — the card-25030c8e exit-2 refusal is resolved; the flip IS the cutover signal that regression test called for), runbook shape-B note (docs/runbooks/ctrader-broker-runbook.md:348). Evidence: tests/unit/ctrader/test_spot_feed_validation_seams.py 19 tests + tests/test_ftmo_broker_validation.py flip/wiring/LOTS tests = 87 passed at branch tip AND re-run fresh at the merge commit; adjacent order-path regression 14 passed; builder_quality_gate PASS 10/10; script dry-run pipeline exit 0; live mode fails safe at the credential step (no dial, no round-trip receipt — that lands at the supervised window by design). Rin independently re-verified 87+14+QG (artifact rin-verdict-r1.md).

**What would have caught this at checklist stage:**

- Rin r1 L1 (duplicated FTMO env reads with duplicated default literals in connect()) would have been caught by a checklist api_verification assertion pinning single-capture env reads ("grep -c 'FTMO_VALIDATION_INITIAL_BALANCE' scripts/ftmo_broker_validation.py" == 1 within the wiring block) instead of only asserting set_risk_authority appears — the original checklist verified the wiring existed, not its literal hygiene. Concretely: the exact-fix shape (capture floats into locals once) is now in the verdict artifact for future validation-script cards.
- The design risk the checklist DID catch pre-build: the script's former lots*100_000 FX-units assumption would have misconverted XAUUSD/BTCUSD (1 lot != 100_000 units there) and the 0.01-lot cap would have judged converted units, not lots — checklist edge_case "Script volume path: volume_lots passes through as lots (no *100_000 unit conversion)" forced the LOTS-direct design and its regression test (test_volume_calc_lots_path_is_per_symbol_not_fx_assumed).
- A checklist test_plan line naming the real-class preflight flip (not just stub-class refusal coverage) would have surfaced the test_committed_adapter_is_refused_today flip on round 0 instead of during the build; the flip test now carries the cutover-signal docstring.

**Residual risk (honest):** the seams have never touched the live wire — get_last_price returns whatever the tick cache holds at window time and send_market_order's FILLED path is proven only against stubs; the supervised cutover window (shape A: broker daemon stopped, validation as sole session, RULE #1 gate passes on proven-unreachable probe) is the designed catch. The 0.01-lot micro cap is enforced inside the feed seam even if a future caller skips the script-level posture. Known-red carryover: the 5 pre-existing tests/unit/ctrader_broker/test_order_event_correlation.py failures tracked on DEBT card e4ef2c92-eb17-4241-b1d5-6500aa7e624d — untouched by this card (file not in allowed_files, not executed).
