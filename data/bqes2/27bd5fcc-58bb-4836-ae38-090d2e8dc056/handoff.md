# Handoff — card 27bd5fcc-58bb-4836-ae38-090d2e8dc056 (stage-b review JSON non-atomic write)

Status: BUILD COMPLETE — not merged, not self-completed, no live-service touches.
Branch: `build/27bd5fcc-stageb-atomic`
Worktree: `wt/27bd5fcc-stageb-atomic`
Base: `460cf6a8` (card 9ba42092 tip; itself based on Ayumi main `0c949c9b`)
Build commit: **`a40bef4e`** (`fix(rsi-stageb): write the review JSON atomically (card 27bd5fcc)`)

## What landed

`scripts/rsi_cycle_runner_stageb.py`

- New helper `_atomic_write_text(path, text)`:
  `mkstemp` in the TARGET's own directory (same filesystem, so `os.replace`
  is atomic) → write → `flush` → `os.fsync` → `os.replace()` onto the target.
  A reader therefore only ever observes the complete previous document or
  the complete new one — never a partial one.
- Fail-loud: any I/O error propagates unchanged; the temp file is removed on
  failure and the previous target file is left intact. No silent partial
  write, no swallowed exception.
- The review-JSON write in `main()` now goes through the helper:
  `out.write_text(...)` → `_atomic_write_text(out, json.dumps(review, indent=2) + "\n")`.

Root cause addressed: card 36dfebd0 added a bounded retry in
`scripts/rsi_v2/anchor_regression.py` (`read_json_recorded()`) as
defense-in-depth against a torn read, but the WRITER itself was never fixed —
`Path.write_text()` truncates then writes IN PLACE, so a concurrent reader
(the anchor-regression / recorded-input path, or a parallel cycle) could
observe a truncated JSON document mid-write.

Scope check: grep-verified that the review JSON was the file's ONLY in-place
write (`write_text`) — the per-trade JSONL emitter already writes via
tmp + `os.replace`. No other same-class in-place write exists in that path.

`tests/test_stageb_duckdb_reload.py` — 3 new tests:

1. `test_atomic_write_text_never_exposes_partial_document` — a reader thread
   parses the target in a tight loop while the real writer helper rewrites a
   large (2×2000-cell) payload 80 times; every observed parse must succeed
   and every observed document must be a complete one. No temp files left.
2. `test_atomic_write_text_fails_loud_and_leaves_target_intact` — an I/O
   error propagates AND the previous document on disk stays intact, with no
   temp file left behind.
3. `test_stageb_review_write_path_is_atomic` — source assertion: the review
   JSON is no longer written in place.

## Base / pre-existing failures

The branch is rebased onto card **9ba42092**'s tip (`460cf6a8`), which
repairs 4 PRE-EXISTING failures in the two targeted script test files.

Verified pre-existing by `git stash` + re-run at base `0c949c9b`:
**4 failed, 7 passed** — identical set without this change
(`test_floor_version_hash_unchanged`, `test_cycle_id_is_003`,
`test_walk_signals_is_session_aware`, `test_walk_signals_lbo_config_class`).

Card 27bd5fcc's own base is Ayumi main `0c949c9b`; card 9ba42092 (same
dispatcher batch, sibling card) repairs those failures and also removes the
`/home/<user>/` placeholder from the same file. Stacking on its tip keeps the
two cards conflict-free in `scripts/rsi_cycle_runner_stageb.py` and lets the
targeted suite go green. Both cards remain separate commits/branches for the
orchestrator to review and merge.

## Verification (targeted only — HR5; never directory-level or full-suite)

Command (from the worktree, under the CPU fence):

```
CPU_GUARD_SCRIPT=/home/ava-agent/.openclaw/workspace/scripts/cpu_guard.sh \
bash scripts/run_test_scope.sh \
  tests/unit/test_stageb_duckdb_direct.py \
  tests/test_stageb_duckdb_reload.py \
  tests/scripts/test_rsi_cycle_runner_stageb_windows.py \
  tests/scripts/test_rsi_cycle_runner_stageb_cycle3.py
```

Result: **44 passed in 47.09s** (41 inherited from card 9ba42092's tip + 3
new).

Quality gate:

```
python3 scripts/builder_quality_gate.py \
  --workspace /home/ava-agent/projects/Ayumi/wt/27bd5fcc-stageb-atomic \
  --files scripts/rsi_cycle_runner_stageb.py,tests/test_stageb_duckdb_reload.py \
  --skip-tests --skip-mypy
→ Builder Quality Gate: PASS (6 passed, 0 failed, 0 skipped)
```

Worktree clean after commit (`git status --short` → empty).

## Review / merge notes

- Merge order suggestion: card 9ba42092 first (`3e902a3c`), then card
  27bd5fcc (`a40bef4e`) — the latter is already based on the former's tip.
- Rin review + merge are orchestrator-owned; this build does NOT self-approve
  and does NOT complete the card.
- No protected path touched; no gateway/config/credentials change; no live
  DB or service interaction (the atomicity test uses a tmp dir only).
