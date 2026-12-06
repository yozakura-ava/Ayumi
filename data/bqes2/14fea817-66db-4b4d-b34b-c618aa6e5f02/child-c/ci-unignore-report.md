# CI ignore-list un-ignore report — child C

Card: `e0bac18e-cc54-47ec-87a8-1ca0addcf73f` ([DEBT][AYUMI] Hermetic full-run
recipe doc + CI un-ignore report)
Parent card: `14fea817-66db-4b4d-b34b-c618aa6e5f02`
Branch: `autodev/hermetic-14fea817` (worktree `/home/ava-agent/projects/Ayumi/wt/14fea817`)
Base for this report: `bb752280` (child B tip; children A `ad071fd8` / B `bb752280` are
already committed and are NOT touched here)
GIT-LANE: no workboard card was claimed, commented on, or completed.

**No production code change and NO edit to `.github/workflows/ci.yml`** (that file is
not in this card's `allowed_files`). This document is the deliverable; the verdict
below is advisory input for whoever owns `ci.yml`.

---

## 1. The count discrepancy: 8 vs 9 — RESOLVED

`ci.yml` carries **8** `--ignore=` entries today. The "9" in the parent card's
brief is the **pre-`55124f8e`** count.

`git show 1547502e:.github/workflows/ci.yml` (Initial import) had **9**:

```
--ignore=tests/unit/backtest/test_close_path_fidelity.py     <-- the 9th
--ignore=tests/unit/core/test_sweep_runner.py
--ignore=tests/unit/forward_test/test_blend_position_close.py
--ignore=tests/unit/risk/test_kill_switch_harness_isolation.py
--ignore=tests/unit/test_blend_position_mapping_live.py
--ignore=tests/unit/test_blend_runner_caller_contract.py
--ignore=tests/unit/test_blend_runner_signal_id_contract.py
--ignore=tests/unit/test_blend_runner_signal_stats_wiring.py
--ignore=tests/unit/core/test_blend_optimizer.py
```

Commit **`55124f8e`** ("test(ci): retire 75b24f98 SL-fill-at-level tests per Option A
ruling", `DELEG-REF: 7a3cc001-15b8-49e6-9607-0b71a75d1bb8`) **dropped the
`test_close_path_fidelity.py` token** — it deleted 3 xfailed fill-at-level tests and
pointed the ignore at a file that then passed (`8 passed, 0 failed`).

So:

- **9 = 8 + `tests/unit/backtest/test_close_path_fidelity.py`**, removed by `55124f8e`.
- That 9th entry is **out of scope for this card** (it belongs to parent card
  `7a3cc001`, already closed by `55124f8e`).
- The remaining **8** are the ones evaluated below.

All 8 remaining tokens are still present verbatim on the current branch tip
(`.github/workflows/ci.yml` ~L95, `IGNORES=` in the `lint-test` job's "Run tests"
step).

---

## 2. How the verdict was reached (evidence, not opinion)

The 8 entries were all inherited from the Initial import (`1547502e`) — **none was
re-verified when it was added**, so no commit message explains any of them. The
verdict below is therefore built from (a) the code/test history that touches each
file and (b) targeted green runs on this branch.

All runs below were **targeted** (explicit `*.py` files via
`scripts/run_test_scope.sh`), fenced by `cpu_guard.sh`, with
`AYUMI_TEST_HERMETIC=1`, `TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest`,
`CPU_GUARD_SCRIPT=/home/ava-agent/.openclaw/workspace/scripts/cpu_guard.sh`.
**No full `tests/unit` run was performed** (that is orchestrated separately).

### 2a. Per-file targeted run (each file alone)

| # | File | Result | Exit |
|---|---|---|---|
| 1 | `tests/unit/core/test_sweep_runner.py` | 9 passed | 0 |
| 2 | `tests/unit/forward_test/test_blend_position_close.py` | 10 passed | 0 |
| 3 | `tests/unit/risk/test_kill_switch_harness_isolation.py` | 17 passed | 0 |
| 4 | `tests/unit/test_blend_position_mapping_live.py` | 48 passed | 0 |
| 5 | `tests/unit/test_blend_runner_caller_contract.py` | 5 passed | 0 |
| 6 | `tests/unit/test_blend_runner_signal_id_contract.py` | 6 passed | 0 |
| 7 | `tests/unit/test_blend_runner_signal_stats_wiring.py` | 12 passed | 0 |
| 8 | `tests/unit/core/test_blend_optimizer.py` | 12 passed | 0 |

### 2b. Order-dependence probes

| Probe | Command (targeted) | Result | Exit |
|---|---|---|---|
| A | the 8 ignored files together | **119 passed** | 0 |
| B | the 8 files **+ the known polluter** `tests/unit/ctrader/test_forward_test_flag_persistence.py` | **124 passed** | 0 |
| C | the 8 files **+ every** `tests/unit/ctrader/*.py` | **319 passed, 2 deselected** | 0 |

Probe B is the direct regression check for the child-B defect (the polluter that
used to break `test_sweep_runner.py`); probe C widens it to the whole polluter
directory. Both are green on this branch.

---

## 3. Per-IGNORE verdict

Legend — **UN-IGNORE-CANDIDATE**: the defect that caused the ignore is fixed at
source on this branch, and the file is green targeted, alone and under the known
order-dependence polluters. **HOLD**: a residual risk remains that only a
full-suite (xdist) run can settle.

| # | Ignored path | Why it was failing (root cause found) | Fixed by | Verdict |
|---|---|---|---|---|
| 1 | `tests/unit/core/test_sweep_runner.py` | Order-dependent **sys.modules identity breakage**: `tests/unit/ctrader/test_forward_test_flag_persistence.py` installs a fake `backtest` package tree at import time and then evicted every `backtest*` key — including the real `backtest.parameter_sweep.sweep_runner` the victim had already imported at collection — so `ProcessPoolExecutor.submit` died with `PicklingError: Can't pickle _worker_entry`. | Child B `5a123929` — snapshot/restore the real `backtest.*` modules around the stub install. No test-order pinning, no weakened assertion. | **UN-IGNORE-CANDIDATE** (strongest of the 8: bisected root cause + fixed at source + probe B/C green) |
| 2 | `tests/unit/forward_test/test_blend_position_close.py` | Order-dependent close re-classification: `BlendForwardTestRunner` without a configured `position_context_path` falls back to the repo-relative `data/blend_position_context.jsonl` (gitignored, persists across runs); stale records flip `exit_reason` and trip the repo-data-write guard. | `551c653e` — `BLEND_POSITION_CONTEXT_PATH` pinned to a per-test `tmp_path` (+ session scratch). | **UN-IGNORE-CANDIDATE** (residual: the shared-store class of failure is fixed, but this file is a blend-close-ordering file — see §5) |
| 3 | `tests/unit/risk/test_kill_switch_harness_isolation.py` | **Host-environment failure, not a logic failure**: the harness-isolation fixtures built their "production path" under root-owned `/opt` → `PermissionError` on `mkdir` for a non-root test user, so the production-path simulation never ran. | `f8f0d5bb` — fixtures retargeted from `/opt` to `/var/tmp` (writable, still outside the tmp-prefix list so it still resolves as a production path). Ancestor of HEAD. | **UN-IGNORE-CANDIDATE** (host-environment cause; nothing to do with the collector/hermetic seam) |
| 4 | `tests/unit/test_blend_position_mapping_live.py` | Same shared `data/blend_position_context.jsonl` store as #2 → live position/signal mapping re-classified closes and tripped the data-guard teardown. | `551c653e` (pinned the context path) + `08ac0497` (aligned the close-seam/mapping-live expectations with the merged `4efc2be8`/`87a0d80a` semantics). | **UN-IGNORE-CANDIDATE**, but the **weakest** of the four order-dependent entries — `551c653e`'s own message says it fixed "2 of 3" of this file's order-dependent failures at that time. Confirm in the full run before removing the token. |
| 5 | `tests/unit/test_blend_runner_caller_contract.py` | **Static/AST contract test** over `scripts/launch_blend_forward_test.py` + an integration drive of `BlendForwardTestEngine._route_signal`. Historically red on a *path-resolution* problem (`'$AYUMI_ROOT/scripts/launch_blend_forward_test.py'` → `FileNotFoundError`, so the contract was never actually enforced). | The test now resolves its own workspace root (`<root>/tests/unit/<file>.py` → `parents[2]`, with `AYUMI_ROOT` used only when it really contains the launcher), so it works in a bare pytest run, in a worktree, and with a stale/unset `AYUMI_ROOT`. | **UN-IGNORE-CANDIDATE** — no live-data, no collector, no shared-store dependency; the file is self-contained. |
| 6 | `tests/unit/test_blend_runner_signal_id_contract.py` | Same contract-test shape as #5: locks `BlendForwardTestRunner.make_signal_id()` as the canonical id constructor and AST-checks the launcher and the engine for local id construction. | Same workspace-root resolution fix as #5. | **UN-IGNORE-CANDIDATE** — self-contained, no shared-store dependency. |
| 7 | `tests/unit/test_blend_runner_signal_stats_wiring.py` | **Host/permission failure on the write path**: `on_fill` → `StatePersistence.save` → `_atomic_write` mkstemps in the *state path's* directory, so `state_path="/dev/null"` raised `PermissionError` as non-root (recorded as a `[FINDING]` in `docs/sprints/b761beaf-build-report.md`). | The test's `_build_runner` takes a `state_path` override and the `on_fill` test points it at `tmp_path/risk_state.json` (commit `41d2ce27`, `DELEG-REF: 59a94fc9-…`). **Note:** `41d2ce27` is not an ancestor of HEAD, but `git diff HEAD 41d2ce27 -- <file>` is **empty** — the identical fix content is present on this branch (it arrived via the Initial-import lineage), so the fix is in place. | **UN-IGNORE-CANDIDATE** — the failure was a fixture path problem, not a production-logic problem; no production file was touched. |
| 8 | `tests/unit/core/test_blend_optimizer.py` | **Two** live-host couplings: (a) `StrategyBlendOptimizer`'s `HistoricalSignalProvider` cached generated signals under `data/signals` relative to CWD → the test wrote into the shared repo `data/` tree and raced the live collector's own writes; (b) the backfill guard's `/proc` scan always saw the live collector daemon → the guard failed the test outright. | Child A `6f82f3a8` — the optimizer's signal cache is pinned to `tmp_path` (no `ml/signal_provider.py` change needed), and `tests/conftest.py` gained `skip_if_live_collector_present()` so a collector-owned host yields an explicit skip instead of a failure. | **UN-IGNORE-CANDIDATE** — this is the entry the hermetic seam was built for; it is green here with `AYUMI_TEST_HERMETIC=1`. |

### Verdict summary

- **8 of 8 are un-ignore candidates.** Every entry has a *named* root cause that
  is fixed **at source** on this branch (or is a host-environment/fixture problem
  that has no bearing on CI), and every file is green targeted — alone, together,
  and against the known order-dependence polluters.
- **None of the 8 is caused by the live collector daemon per se.** The collector
  coupling was real but narrow: only #8 (`test_blend_optimizer.py`) hit it
  directly, and child A closed it with the hermetic seam plus the `tmp_path` cache
  pin. #1 was an `sys.modules` pollution bug, #2/#4 a shared on-disk store, #3 a
  root-owned `/opt` fixture, #7 a `/dev/null` mkstemp, #5/#6 a path-resolution
  bug. **Conclusion: the hermetic seam alone does not un-ignore anything** — the
  seam is necessary for #8, not sufficient for the list.
- **The un-ignore is not free in CI terms.** In CI the ignores are applied to
  `pytest tests/unit … -n auto` (xdist), not to a serial run. Order-dependent
  failures are exactly the failure class that only shows up under xdist's
  different collection/distribution order. Every probe above was serial.

---

## 4. What CI would look like after an un-ignore (advisory only — not applied)

`.github/workflows/ci.yml` is **not** in this card's `allowed_files`, so this
card makes **no change** to it. For the owner of that file, the candidate edit is
to drop the 8 tokens from `IGNORES` — but the evidence supporting that is the
*targeted* evidence above, and it should be re-confirmed by the separately
orchestrated full `tests/unit` run at this branch tip before the tokens are
removed. Recommendation: land the un-ignore **in its own card**, after a green
full run, and drop the tokens **one at a time** (or in one commit with the full
run as its proof) so a regression is attributable to a single file.

---

## 5. Risks

1. **xdist is untested for these 8 files.** CI runs `-n auto`. All evidence here
   is serial. Order-dependence under a distributed collection order is precisely
   what produced entries #1, #2 and #4 in the first place, and a serial green is
   *not* proof of a parallel green. **This is the single biggest risk in the
   report.** → Mitigation: the full run must be the proof; consider keeping the
   tokens until a green `-n auto` full run at this tip exists.
2. **#4 is the weakest candidate** (`test_blend_position_mapping_live.py`).
   `551c653e` fixed "2 of 3" of its order-dependent failures; the third was not
   accounted for in that commit's message. Green targeted does not close that
   gap.
3. **#2 remains order-sensitive by construction.** Its subject *is* the blend
   close path, whose shared store (`data/blend_position_context.jsonl`) was the
   original failure. The store is now pinned per test — but the pinning is a
   fixture, so a *new* shared-store user added later would reintroduce the class.
4. **Host coupling can return.** #3 and #7 failed because of *host* properties
   (root-owned `/opt`, non-root `/dev/null`), not logic. Any new host (a
   different CI image, a different uid) can reintroduce them. A green here is a
   statement about *this* host.
5. **The hermetic seam must stay fail-closed.** `AYUMI_TEST_HERMETIC=1` relaxes
   only the *other-process* `/proc` scan; the in-process `AYUMI_COLLECTOR=1`
   guard still raises, and with the flag unset nothing changes. Any future
   widening of the seam (e.g. relaxing the in-process check, or making the test
   skip helper unconditional) would silently remove the production single-
   connection protection that these tests exist to protect.
6. **The `skip_if_live_collector_present()` helper converts a loud failure into a
   skip *only under the flag*.** In CI (no collector) it never triggers; on a
   collector-owned host without the flag it is a no-op and the test fails loudly.
   That is correct — but it means a CI run and a hermetic local run have
   *different* pass/fail semantics for #8. A green CI does not prove the
   collector-host path is exercised; it only proves the collector-host path is
   not *needed*.
7. **Report scope.** This is an assessment of 8 inherited ignore tokens, not an
   audit of the whole CI suite. Other order-dependent files outside the ignore
   list may exist; un-ignoring these 8 will not reveal them.
