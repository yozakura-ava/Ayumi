# Handoff — card 9ba42092-914b-471f-85af-1d177e69f741 (stageb LIVE_DB_DEFAULT placeholder)

Status: BUILD COMPLETE — not merged, not self-completed, no live-service touches.
Branch: `build/9ba42092-stageb-live-db` (worktree `wt/9ba42092-stageb-live-db`)
Base: `0c949c9b774f1b53cabfa33ebfd9166c295117fb` (Ayumi main)
Build commit: **`3e902a3c903cadb7d24df714c9b43e876d5b1ee7`** (`3e902a3c`)
Handoff commit: this file, same branch.

## What landed

1. **`scripts/rsi_cycle_runner_stageb.py`**
   - Deleted `LIVE_DB_DEFAULT = Path("/home/<user>/projects/Ayumi/data/ayumi_market.duckdb")`.
   - Added `_resolve_live_db(repo_root=None)` — mirrors the already-landed
     `_resolve_live_db()` in `scripts/rsi_v2/cycle_runner.py` (card 36dfebd0):
     `AYUMI_MARKET_DB` (when set) → repo-local `data/ayumi_market.duckdb`
     resolved relative to **this file's** repo root (never the cwd) → else
     `SnapshotError` naming **every** path tried. Pure: no wall-clock, no
     network, no cwd lookup.
   - `snapshot_market_db()` now calls the resolver when `live_db` is `None`.
   - Module docstring: the placeholder interpreter path reworded.

2. **`scripts/factory/export_h1_from_snapshot.py`**
   - `--live-db` was parsed but **never passed through**; it is now forwarded.
   - Works with no `live_db` argument: it inherits the shared resolution
     (import at line 44 still resolves; the call at ~248 obtains provenance
     without supplying `live_db`).
   - Help text no longer names the retired `LIVE_DB_DEFAULT`.

3. **Tests** (all within `allowed_files`)
   - `tests/unit/test_stageb_duckdb_direct.py` — 7 new tests: env precedence,
     repo-local fallback, failure message names every path tried, determinism
     (same input twice → identical path), snapshot-with-no-`live_db`-arg via
     `AYUMI_MARKET_DB`, factory-export shares the resolver, and a source-scan
     asserting the placeholder is gone from the runner.
   - `tests/scripts/test_rsi_cycle_runner_stageb_cycle3.py` — repaired a stale
     API (`R.CYCLE_ID` → `R.CYCLE_ID_DEFAULT`) and a missing market source:
     the fixture now inits from the **frozen repo-tracked deep CSV**, never the
     live DB.
   - `tests/scripts/test_rsi_cycle_runner_stageb_windows.py` — floor-hash pin
     repaired (see "pre-existing failures" below).

## Pre-existing failures found and repaired (all in `allowed_files`)

Verified pre-existing by `git stash`-ing this change and re-running at base
`0c949c9b` — **identical 4 failures** before my change.

- `cycle3`: asserted a bare `R.CYCLE_ID` attribute the runner had renamed to
  `CYCLE_ID_DEFAULT`; and called `load_bars()` with no market source.
- `windows`: pinned `floor_version_hash` to `b237c56e...`. That is the hash of
  the governing spec line **before** the repo's fresh-history import renamed
  the Owner lane in that line ("Craig-owned config" → "Owner-owned config",
  "only Craig sets them" → "only Owner sets them"). The anchor hashes the
  whole source **line**, so a prose-only terminology rename moved the hash.
  History check: `b237c56e8bd9` = pre-rename line hash at `c9b1ccce`;
  `2b08bd2e802e` = current line hash. **The governed value is unchanged** —
  the R:R floor still reads `1.5`, now asserted directly. The spec docstring
  pin at `docs/specs/ayumi-rsi-v1-stage-b-draft.md:102` still reads
  `b237c56e` and was **not** touched (outside `allowed_files`).

## Test proof (targeted only, HR5 — never directory-level or full-suite)

```
$ cd wt/9ba42092-stageb-live-db
$ CPU_GUARD_SCRIPT=/home/ava-agent/.openclaw/workspace/scripts/cpu_guard.sh \
  TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest \
  bash scripts/run_test_scope.sh \
    tests/unit/test_stageb_duckdb_direct.py \
    tests/test_stageb_duckdb_reload.py \
    tests/scripts/test_rsi_cycle_runner_stageb_windows.py \
    tests/scripts/test_rsi_cycle_runner_stageb_cycle3.py
==> Running scope: single-file (4 files)
==> pytest: /home/ava-agent/projects/Ayumi/.venv/bin/pytest (guard: .../cpu_guard.sh, agent: tsubaki)
cpu_guard: scope cpuguard-tsubaki-<pid>.scope (cpu<=3, mem<=6G, swap=0, outside gateway cgroup)
collected 41 items

tests/unit/test_stageb_duckdb_direct.py ..........................       [ 63%]
tests/test_stageb_duckdb_reload.py ....                                  [ 73%]
tests/scripts/test_rsi_cycle_runner_stageb_windows.py ......             [ 87%]
tests/scripts/test_rsi_cycle_runner_stageb_cycle3.py .....               [100%]

============================== 41 passed in 45.01s ==============================
```

Quality gate (Step 4 of pre-commit-verification):

```
$ .venv/bin/python scripts/builder_quality_gate.py --files "<5 changed files>" \
    --skip-tests --skip-mypy --workspace "$(pwd)"
Builder Quality Gate: PASS
Files checked: 5 | Checks: 12 passed, 0 failed, 0 skipped
  ✓ py_compile ×5   ✓ ruff ×5   ✓ path_constant_consistency   ✓ unwired_function
Report: data/ops/quality_gate_reports/20261206T122031.json
```

End-to-end exporter check (AC2 — no `--live-db`, env-only):

```
$ AYUMI_MARKET_DB=/tmp/exp_e2e/synth.duckdb \
  .venv/bin/python scripts/factory/export_h1_from_snapshot.py \
    --symbols EURUSD --out-dir /tmp/exp_e2e/out --min-bars-h1 100 --force
[snapshot] taking torn-guarded snapshot of the live DB (live DB never opened; writer untouched)...
[snapshot] sha256=522eb928... torn_guard={'attempts_used': 1, 'torn': False}
[EURUSD] H1 rows=500 ... floor=100 pass=True verdict=scoreable_but_thin
[XAUUSD] tracked H1 n=15003 floor=100 pass=True ...
EXIT=0
```

Failure path (AC1 observability — names every path tried):

```
$ env -u AYUMI_MARKET_DB .venv/bin/python -c "import rsi_cycle_runner_stageb as sb; sb.snapshot_market_db()"
SnapshotError: live database is missing; tried: repo-local=/…/wt/9ba42092-stageb-live-db/data/ayumi_market.duckdb
```

## Grep proof (AC4)

Card AC4 asks for zero `/home/<user>/` literals under `scripts/` and
`src/forex_bot/`. **That is not fully satisfiable within this card's
`allowed_files`** — the literal also appears in 18 unrelated files that this
card is not allowed to touch.

- In-scope surface (`allowed_files`): **ZERO hits** for `home/<user>` and for
  `LIVE_DB_DEFAULT`.
- Repo-wide tracked-file count: **29 at base → 27 at HEAD**. I removed exactly
  the 2 stageb hits (docstring line 28 + `LIVE_DB_DEFAULT` line 202) and
  introduced none.

Residual 27 are pre-existing and out of `allowed_files`. Two are stale prose
comments in `scripts/rsi_v2/cycle_runner.py` (lines 358 and 403) that still
describe the now-removed placeholder — **stale-comment finding, worth a
follow-up card**. The rest are unrelated scripts (`sample_spreads.py`,
`hopper_watchdog.sh`, `close_broker_position.py`, `run_test_scope.sh`'s
`CPU_GUARD_SCRIPT` default, etc.). Not touched here (would breach
`allowed_files`).

## Next step for the reviewer

1. Review `3e902a3c` (build) + the handoff commit.
2. Rin review, then merge (no-ff) per the normal sweep. **Not merged by me.**
3. Card not self-completed — the claim token stays with Reina.
