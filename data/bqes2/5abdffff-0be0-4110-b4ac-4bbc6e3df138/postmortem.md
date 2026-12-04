# Postmortem — card 5abdffff-0be0-4110-b4ac-4bbc6e3df138 (stale arm-time gate script fix)

Builder: tsubaki (build lane subagent, dispatched by Reina).
Branch: `tsubaki/gate-armts-5abdffff` (base main 49d8def5), build commit `32f64beb`.

## What was built

`scripts/check_ladder_close_attribution.py` rewritten around arm-time resolution:

1. **Arm time precedence** `--arm-ts` arg > `AYUMI_LADDER_ARM_TS` env > newest
   `Logging initialized` line in the engine log (`AYUMI_ENGINE_LOG` or
   `<repo>/logs/forward_test.log`, derived from the artifacts dir). Naive
   timestamps treated as UTC; log source reported in output JSON as
   `arm_ts_source`.
2. **Counting**: ALL close rows after the arm time are inspected (the old
   script hard-coded `ARM_TS = 2026-12-01T15:06:45` and truncated at the first
   3 closes — all pre-tiering manual closes — so it exited 2
   ATTRIBUTION_ABSENT forever). Pre-arm rows ignored; legacy single-rung keys
   still accepted.
3. **Exit contract** (header-documented, preserved): exit 0 when ≥ NEEDED(3)
   closes all attributed (PASS) or fewer than 3 (PENDING_CLOSES, including
   zero closes / no arm source); exit 2 on ANY unattributed post-arm close
   (ATTRIBUTION_ABSENT if none attributed, else PARTIAL).

## Verification (evidence)

- `python3 -m py_compile` on both touched .py files: OK.
- Targeted fixture test, single file, never a directory:
  `TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest
  CPU_GUARD_SCRIPT=.../cpu_guard.sh CPU_GUARD_NO_CGROUP=1 bash
  scripts/run_test_scope.sh tests/unit/test_ladder_close_attribution.py`
  → `12 passed in 2.70s`.
- REAL run against a copy of the live ledger (read-only on the engine tree;
  artifacts output redirected to a temp dir), arm time log-derived:
  `LADDER-CLOSE-CHECK: PARTIAL closes=7 attributed=4 -> ...`, `EXIT=2`,
  `arm_ts=2026-12-04T16:31:55+00:00 arm_ts_source=log`. The live ledger is
  genuinely PARTIAL — 3 post-arm closes lack ladder_rungs, correctly reported.

## outcome_r=None finding (reference only, NOT fixed here)

Confirmed the T0 sample: XAUUSD trade `live/308585474` close row
`2026-12-04T16:24:20.754090+00:00` has `outcome_r=None`, `outcome_r_gross=None`,
`pnl=None`, `exit_reason="broker"` — yet `ladder_rungs` IS present with a real
`r_multiple` (1.0433, per_tick_reconcile). Same shape as the pre-arm 11-30
reconcile rows. This matches the known None-pnl close-row item: broker-side
close rows carry rung attribution but no outcome/pnl until reconcile backfill.
Consistent, known item — no change made on this card.

## What would have caught this at checklist stage

A pre-build checklist line asking "does the gate's hard-coded timestamp/restart
marker still describe the current era?" — i.e. treating every literal arm/arm-
time constant in a live gate script as a freshness-checked symbol at checklist
stage — would have surfaced the stale ARM_TS before this script ever shipped
its false ATTRIBUTION_ABSENT.

## Deviations

- **BQES FOOTER tier refused by a workspace tooling bug** (not card-scoped):
  `bqes_check.py --stage footer` fails with `card contract evaluate error:
  'ContractVerdict' object has no attribute 'ok'` — the `cc` module API drifted
  from what bqes_check.py expects. Fell back to LIGHT tier (this checklist +
  postmortem) per the card's explicit fallback instruction. Left as
  [DEBT] for the workspace owner; not fixed here.
- `--card-notes-file` guard also demanded a durable sp source; card is 1-row
  debt so `data/bqes2/5abdffff.../card-notes.txt` carries `sp_estimate: 0.5`
  (unused after fallback, kept for provenance).

## Handoff

Merge, Rin review dispatch and card status beyond this handoff are owned by
the orchestrator (Reina). Worktree `/home/ava-agent/projects/wt/gate-armts-5abdffff`
left clean at the docs commit on `tsubaki/gate-armts-5abdffff`. Script-only
change — no deploy/restart; live tree picks it up on next pull.

---BUILD-METADATA---
card_id: 5abdffff-0be0-4110-b4ac-4bbc6e3df138
build_id: 5abdffff-gate-armts-20261204
builder: "tsubaki (build lane subagent)"
build_date: "2026-12-04"
skills_used: [worktree-scoped-verification]
tools_used: [exec, edit, write, workboard-tool-api]
models_used: [zai/glm-5.3-flash]
review_rounds: 0
issues_found: {r1: {critical: 0, high: 0, medium: 1, low: 0}}
total_issues: 1
test_status: pass
time_started: "2026-12-04T19:17:00Z"
time_completed: "2026-12-04T19:55:00Z"
integration_points_touched: 0
build_commit: 32f64beb933b9603c3c9b41f16a5b1ca3ca5caee
base_commit: 49d8def5f5f4aa67f1fe18418ff4d0497fedc75e
allowed_files: [scripts/check_ladder_close_attribution.py, tests/unit/**, data/bqes2/5abdffff-0be0-4110-b4ac-4bbc6e3df138/**, data/build-checklists/5abdffff-0be0-4110-b4ac-4bbc6e3df138.json]
---END-BUILD-METADATA---
