# Guard matrix

| AC | Guard | Evidence |
|---|---|---|
| AC1 | refusal remains fail-closed (`False`), severity lowered | targeted suite green |
| AC2 | INFO only for confirmed volume-truth close; fault paths unchanged | targeted suite green; structural guard fails when either caller or `_confirm_pending_slice` is reverted to CRITICAL |
| AC3 | lot-valued risk calculation consumes lots, not wire raw volume | targeted suite green |
| AC4 | mismatched server stop defers before target/amend | targeted suite green |

Guard replay: changed `_confirm_pending_slice` INFO to CRITICAL and the AC2
test failed (1 failed), then restored it and the test passed. The per-tick
caller is pinned by the same test. `rg CRITICAL` over changed production files
finds only stats-recording, send/verification failure, and stale-leg
fail-closed fault paths; no routine confirmation path remains.
