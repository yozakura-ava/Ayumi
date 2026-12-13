# c260a5d2 builder postmortem

- Result: normalized broker position numeric fields at the build-plan boundary and added typed fail-closed refusal.
- Tip: f5a30b3b5e38b01282cc5e7f86c1e6aeeeb32529 (merged to main da1380f236d850f0bd62279c10e7a01dfbba75cf; tests commit 070b2edf8687d253e2eac37ac966c1abfed0256e; record corrected by the orchestrator on main because this file cannot contain the hash of the commit that last wrote it)
- Added evidence tests A-F: 70 remediation tests passed.
- Scoped checks: amend verdict 18 passed; cTrader amend 17 passed; safety scripts 19 passed.
- Guard matrix: G1 48 failed/22 passed; G2 8 failed/62 passed; G3 8 failed/62 passed; G4 12 failed/58 passed; G5 3 failed/67 passed. Each mutation was restored with SHA-256 equality asserted.
- Quality gate: PASS (run with TEST_SCOPE_PY_PYTEST set).
- No live broker socket was used.

---BUILD-METADATA---
card_id: c260a5d2-ac5b-4ef2-b020-176b27dd03bf
build_sha: f5a30b3b5e38b01282cc5e7f86c1e6aeeeb32529
lane: light
---END-METADATA---
