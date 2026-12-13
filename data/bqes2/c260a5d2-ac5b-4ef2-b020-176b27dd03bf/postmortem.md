# c260a5d2 builder postmortem

- Result: normalized broker position numeric fields at the build-plan boundary and added typed fail-closed refusal.
- Tip: f5a30b3b5e38b01282cc5e7f86c1e6aeeeb32529 (merged to main da1380f236d850f0bd62279c10e7a01dfbba75cf; tests commit 070b2edf8687d253e2eac37ac966c1abfed0256e).
- Added evidence tests A-F: 70 remediation tests passed.
- Scoped checks: amend verdict 18 passed; cTrader amend 17 passed; safety scripts 19 passed.
- Guard matrix: G1 48 failed/22 passed; G2 8 failed/62 passed; G3 8 failed/62 passed; G4 12 failed/58 passed; G5 3 failed/67 passed. Each mutation was restored with SHA-256 equality asserted.
- Quality gate: PASS (run with TEST_SCOPE_PY_PYTEST set).
- No live broker socket was used.
- Artifact citations: tests/test_remediate_position_sl.py:368 test_string_entry_price_live_repro_is_normalised; tests/test_remediate_position_sl.py:389 test_bad_position_fields_refuse_before_lookup; scripts/ops/remediate_position_sl.py:122 _normalise_position; scripts/ops/remediate_position_sl.py:101 BadPositionFieldError.
- Build rework r1 (orchestrator gate): round 0 shipped the script with no tests; mutants G1/G4 stayed green. Fixed in round 1.
- Rin review: APPROVE round 1, one LOW (manifest/postmortem cited earlier build tips) - accepted as cosmetic.
- Record note: this file cannot hold the hash of the commit that last writes it, so build_sha and the required metadata fields were completed on main by the orchestrator at close (record commits only, no code change).
- What would have caught the Rin r1 LOW at checklist stage: a pre-handoff step that runs the postmortem validator and writes build_sha from the final tip - a postmortem cannot cite the hash of the commit that last edits it, so the record has to be verified after the last commit.
- What would have caught the round-0 rework (no tests) at checklist stage: a pre-build checklist item requiring a named test per acceptance criterion that names tests, plus the builder running the guard matrix itself before handoff instead of leaving it to review.

---BUILD-METADATA---
card_id: c260a5d2-ac5b-4ef2-b020-176b27dd03bf
build_sha: f5a30b3b5e38b01282cc5e7f86c1e6aeeeb32529
lane: light
builder: tsubaki
skills_used: [workboard-management]
tools_used: [exec, edit, workboard]
models_used: [openai/gpt-5.6-luna]
review_rounds: 1
issues_found: {r1: {critical: 0, high: 0, medium: 0, low: 1}}
total_issues: 1
test_status: pass
time_started: "2026-12-13T22:22:38+00:00"
time_completed: "2026-12-13T22:41:46+00:00"
integration_points_touched: 2
---END-METADATA---
