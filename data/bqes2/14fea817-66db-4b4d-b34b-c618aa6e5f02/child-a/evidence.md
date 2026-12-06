# Child A evidence — 334b15d5-974f-49df-87ce-f92e7e006532

Card: [DEBT][AYUMI] Hermetic collector seam + skip paths (1.25 SP)
Parent card: 14fea817-66db-4b4d-b34b-c618aa6e5f02
Branch: `autodev/hermetic-14fea817` (worktree `/home/ava-agent/projects/Ayumi/wt/14fea817`)
Base: 8c41a4f3

## Seam decision (precise)

Two cooperating pieces, both keyed on `AYUMI_TEST_HERMETIC=1`:

1. **Source seam** — `src/forex_bot/data/backfill.py`
   - The `/proc` other-process detection was extracted out of
     `ensure_no_live_collector()` into a new module-level function
     `live_collector_pids() -> list[int]` (self excluded, best effort).
   - `ensure_no_live_collector()` keeps the **in-process** check
     (`AYUMI_COLLECTOR=1` in THIS process) **always fail-closed** — the
     hermetic flag does NOT relax it.
   - The **other-process** detection is relaxed **only** when
     `AYUMI_TEST_HERMETIC=1`. With the flag unset the guard is byte-for-byte
     the previous fail-closed behaviour.
   - So: **the flag relaxes ONLY the other-uid live-process detection.** The
     in-process `AYUMI_COLLECTOR=1` path still raises under the flag.

2. **Test-side seam** — `tests/conftest.py` (shared helpers)
   - `HERMETIC_ENV_FLAG`, `hermetic_mode_enabled()`,
     `live_collector_pids()` (thin wrapper over the source seam),
     `skip_if_live_collector_present(reason)`.
   - `skip_if_live_collector_present()` is a **no-op unless**
     `AYUMI_TEST_HERMETIC=1`; when the flag is set and a live collector is
     present, it raises `pytest.skip` with an explicit reason naming the
     offending PIDs. Without the flag the default stays fail-closed: no
     silent skips, the real failure surfaces.

Both test files use the shared helper. `tests/unit/data/test_backfill_shared_transport.py`
additionally pins the detection seam (`live_collector_pids` -> `[]`) so the
guard tests are hermetic regardless of the host's process table;
`tests/unit/core/test_blend_optimizer.py` pins the optimizer's signal cache to
`tmp_path` (it previously wrote into the shared repo `data/signals` tree, which
the repo-data-write guard rejects and the live collector also owns) and applies
the shared skip helper.

## Targeted test commands + real exit codes

All runs used the pinned pytest console script and the cpu_guard fence:

```
CPU_GUARD_SCRIPT=/home/ava-agent/.openclaw/workspace/scripts/cpu_guard.sh \
TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest \
CPU_GUARD_AGENT=tsubaki \
bash scripts/run_test_scope.sh <files>
```

| # | Command (targeted, single-file mode) | Exit | Result |
|---|---|---|---|
| 1 | `... scripts/run_test_scope.sh tests/unit/data/test_backfill_shared_transport.py` | **0** | `13 passed in 2.79s` |
| 2 | `... scripts/run_test_scope.sh tests/unit/core/test_blend_optimizer.py` | **0** | `12 passed in 2.99s` |
| 3 | `AYUMI_TEST_HERMETIC=1 ... scripts/run_test_scope.sh tests/unit/core/test_blend_optimizer.py tests/unit/data/test_backfill_shared_transport.py` | **0** | `25 passed in 3.97s` |

No full `tests/unit` run was performed (single sanctioned full run is
orchestrated separately). No OOM-killed child processes.

Raw logs: `test_backfill_shared_transport.txt`, `test_blend_optimizer.txt`,
`test_both_hermetic_flag.txt` (same directory).

### Baseline (before the change, same command #1)

Exit 1 — `4 failed, 2 passed`, all four failures from
`data.backfill.CollectorLiveError: legacy backfill refused: pid 564059 runs
with AYUMI_COLLECTOR=1 (live collector owns the shared cTrader feed)`.
pid 564059 is the live `scripts/cb3_collector.py` daemon on this host.

## Direct guard-behaviour proof (host probe)

```
NO-FLAG raised: legacy backfill refused: pid 564059 runs with AYUMI_COLLECTOR=1 ...
FLAG: did not raise (expected)
FLAG+INPROC raised: legacy backfill refused: AYUMI_COLLECTOR=1 in this process ...
```

Helper probe: `tests.conftest.live_collector_pids() -> [564059]`,
`hermetic_mode_enabled() -> False` (flag unset).

## Targeted seam tests added

`tests/unit/data/test_backfill_shared_transport.py`
- `test_guard_refuses_in_process_collector` (kept green)
- `test_guard_allows_no_collector` (kept green)
- `test_seam_default_guard_raises_when_other_collector_is_live` — flag unset +
  simulated live PID -> still raises
- `test_seam_hermetic_flag_relaxes_other_process_detection` — flag set + live
  PID -> no raise
- `test_seam_in_process_collector_still_raises_under_hermetic_flag` — flag set
  + `AYUMI_COLLECTOR=1` -> still raises
- `test_seam_skip_helper_skips_with_reason_under_hermetic_flag` — flag set +
  live PID -> skip with reason containing the PIDs
- `test_seam_skip_helper_is_noop_without_hermetic_flag`
- `test_seam_skip_helper_is_noop_without_live_collector`
- `test_seam_live_collector_pids_scans_proc`

`tests/unit/core/test_blend_optimizer.py`
- `test_skip_helper_is_noop_without_hermetic_flag`
- `test_skip_helper_skips_with_reason_under_hermetic_flag`

## Files changed

```
$ git diff --name-status 8c41a4f3..HEAD
M	src/forex_bot/data/backfill.py
M	tests/conftest.py
M	tests/unit/core/test_blend_optimizer.py
M	tests/unit/data/test_backfill_shared_transport.py
```

All within `allowed_files`. Child B/C scope (sweep_runner, docs) untouched.
No workboard card was claimed/commented/completed (GIT-LANE: dep-gated).

## Risks / notes

- The hermetic flag is a **test-only** seam. It is read from the environment
  at call time (`os.environ`), never persisted, and only relaxes detection —
  it cannot make the in-process collector path pass.
- `skip_if_live_collector_present()` is a no-op without the flag, so a suite
  run WITHOUT `AYUMI_TEST_HERMETIC=1` on a live-collector host still fails
  loudly (fail-closed default preserved). The orchestrator's full run must
  decide whether to export the flag; the two targeted files pass either way
  because they pin the detection seam / cache dir locally.
- `tests/unit/core/test_blend_optimizer.py` previously wrote
  `data/signals/*.jsonl` into the repo tree and errored under the
  repo-data-write guard (`Failed: Test wrote under <repo>/data/`). Pinning the
  optimizer's `HistoricalSignalProvider` cache dir to `tmp_path` fixes that
  hermetically; it is the same file the card allows, no source change to
  `ml/signal_provider.py` was needed.
- Writing this evidence into the repo `data/` tree *during* a test run trips
  the repo-data-write guard (the guard snapshots `data/` before/after each
  test). Logs were therefore captured in `/tmp` and copied in afterwards.
