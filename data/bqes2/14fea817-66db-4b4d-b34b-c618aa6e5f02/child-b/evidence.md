# Child B evidence — card 7912d5e4 (bisect + fix order-dependent pollution)

Child card: `7912d5e4-06b6-4ddd-b56f-5a995399547b` ([DEBT][AYUMI] Bisect + fix
sweep_runner order-dependent pollution at source)
Parent card: `14fea817-66db-4b4d-b34b-c618aa6e5f02`
Worktree: `/home/ava-agent/projects/Ayumi/wt/14fea817`, branch `autodev/hermetic-14fea817`
Base commit (child A tip): `ad071fd8`

GIT-LANE: no workboard card was claimed, commented on, or completed.

---

## 1. Symptom

`tests/unit/core/test_sweep_runner.py` — 9 tests.
- In isolation: **9 passed** (exit 0).
- After other tests in a full run: **6 failed** (the six `TestSweepRunner`
  tests that submit work to a `ProcessPoolExecutor`).

Failure mode (verbatim from `test_cand_rev_order.txt`):

```
_pickle.PicklingError: Can't pickle <function _worker_entry at 0x72079cc4b3d0>:
it's not the same object as backtest.parameter_sweep.sweep_runner._worker_entry
when serializing dict item 'fn'
when serializing concurrent.futures.process._CallItem state
```

raised from `src/forex_bot/backtest/parameter_sweep/sweep_runner.py:118`
(`results[idx] = future.result()`), i.e. inside `ProcessPoolExecutor.submit`.

## 2. Bisect method

A true full-suite bisect was not available (the single sanctioned full
`tests/unit` run is orchestrated separately), so the bisect was run over
targeted subsets: each candidate polluter file + the victim file, in both
orders, via `scripts/run_test_scope.sh` (single-file mode, explicit `*.py`
paths only — no directory-level pytest, no full `tests/unit` run).

Harness: `run_subset.sh` (this directory). It writes each pytest log to
`/tmp/bqes2-child-b/<label>.txt` during the run and copies it to
`test_<label>.txt` **after** the pytest process exits. (The repo
`.gitignore` ignores any directory named `logs/`, so the tracked evidence
file names follow child A's `test_*.txt` convention.)

> Harness note (why the first attempt looked like a mass failure): the first
> version wrote its log directly into `<repo>/data/bqes2/.../child-b/logs/`.
> The autouse `_guard_repo_data_writes` fixture in `tests/conftest.py` fails
> any test whose run modifies `<repo>/data/`, so the harness's own log file
> was flagged and every test ERRORed at teardown. That was a
> self-inflicted artifact, not pollution — the harness was changed to log
> outside the repo. (13 passed, 13 errors → all "modified:
> data/bqes2/.../cand_adx.txt".)

### Candidate subsets and results (pre-fix)

| # | Command (subset) | Result | Exit |
|---|---|---|---|
| 1 | `tests/unit/core/test_sweep_runner.py` (alone) | 9 passed | 0 |
| 2 | `tests/unit/core/test_adx_calculation.py` + victim | 13 passed | 0 |
| 3 | `tests/unit/core/test_engine_v2.py` + victim | 15 passed | 0 |
| 4 | `tests/unit/core/test_ml_indicators.py` + victim | 24 passed | 0 |
| 5 | `tests/unit/ctrader/test_forward_test_flag_persistence.py` + victim | 14 passed | 0 |
| 6 | `tests/unit/strategies/test_canary_disable.py` + victim | 15 passed, 1 xpassed | 0 |
| 7 | **victim FIRST**, then `tests/unit/ctrader/test_forward_test_flag_persistence.py` | **6 failed, 8 passed** | **1** |

Subset 7 is the minimal reproducing pair. The numpy-RNG candidates named in
the estimate round (subsets 2–4) are **exonerated**: none of them pollutes
`test_sweep_runner.py`.

Note the direction: the pollution is a *collection-time* effect, so it only
manifests when the victim module is imported (collection) BEFORE the
polluter module's import-time stub install. In a full run pytest collects
`tests/unit/core/test_sweep_runner.py` before
`tests/unit/ctrader/test_forward_test_flag_persistence.py`, which is why the
full run fails.

## 3. Polluter identity + leaked state

**Polluter:** `tests/unit/ctrader/test_forward_test_flag_persistence.py`
(exact path, inside the card's declared allowed set: "the single polluting
test file identified by the bisect").

**Mechanism.** At import (collection) time the file calls
`_install_backtest_stub()`, which replaces the real `backtest` package and
~18 `backtest.*` submodules in `sys.modules` with fake stub modules
(tagged `_tsukasa_stub = True`). It then imports the module under test
(`adapters.ctrader.forward_test_engine`) and calls
`_evict_backtest_stub_after_engine_import()`.

That eviction was unconditional:

```python
for key in [k for k in sys.modules if k.startswith("backtest")]:
    sys.modules.pop(key)
```

It removed **every** `backtest*` key — including the REAL modules that
other test modules had already imported at collection time, in particular
`backtest.parameter_sweep.sweep_runner` (imported by
`tests/unit/core/test_sweep_runner.py`).

**Leaked state:** `sys.modules` module-identity breakage. The victim's
`SweepRunner` still holds a reference to the *original*
`backtest.parameter_sweep.sweep_runner` module object and to its
`_worker_entry` function, but `sys.modules["backtest.parameter_sweep.sweep_runner"]`
was replaced (later) by a **freshly re-imported, different module object**
whose `_worker_entry` is a different function object. `pickle` resolves a
function by `__module__` + `__qualname__` and compares **identity**, so
`ProcessPoolExecutor.submit(_worker_entry, ...)` failed with
`PicklingError: Can't pickle ... it's not the same object as
backtest.parameter_sweep.sweep_runner._worker_entry`.

The leaked state is therefore *not* numpy RNG state, *not* module-level
state in `backtest.strategies`/`strategy_legacy`, and *not* fork
inheritance of a RNG — it is `sys.modules` identity of the
`backtest.*` package tree.

## 4. Fix (at source, in the polluting file)

`tests/unit/ctrader/test_forward_test_flag_persistence.py`:

1. `_install_backtest_stub()` now snapshots every pre-existing
   `backtest` / `backtest.*` entry in `sys.modules` into
   `_PRE_STUB_BACKTEST_MODULES` **before** installing the stubs.
2. `_evict_backtest_stub_after_engine_import()` still removes the stubs
   (unchanged semantics for the module under test), but afterwards
   **restores the snapshotted real modules** into `sys.modules`.

Net effect: the stub no longer destroys other modules' real
`backtest.*` bindings, so module identity survives and pickle succeeds.
No test-order pinning, no weakened assertions, no change to the victim
file's assertions.

Files changed by this child:
- `tests/unit/ctrader/test_forward_test_flag_persistence.py` (the polluter)
- `data/bqes2/14fea817-66db-4b4d-b34b-c618aa6e5f02/child-b/**` (evidence)

`tests/unit/core/test_sweep_runner.py` and `tests/conftest.py` were **not**
modified — the fix belongs to the polluter.

## 5. Verification (targeted only)

All runs used:
`CPU_GUARD_SCRIPT=/home/ava-agent/.openclaw/workspace/scripts/cpu_guard.sh
CPU_GUARD_AGENT=tsubaki
TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest
bash scripts/run_test_scope.sh <explicit *.py files> --quiet`

No full `tests/unit` run was performed by this child.

| Label | Command | Result | Exit |
|---|---|---|---|
| `ver_polluter_alone` | `tests/unit/ctrader/test_forward_test_flag_persistence.py` | 5 passed | 0 |
| `fix_rev_order` | victim + polluter (was 6 failed) | **14 passed** | **0** |
| `ver_all_stub_users` | victim + polluter + `test_trendbar_scaling.py` + `test_canary_disable.py` | 26 passed, 1 xpassed | 0 |
| `ver_ctrader_dir` | all `tests/unit/ctrader/*.py` + victim | 209 passed, 2 deselected | 0 |
| `cand_adx` / `cand_enginev2` / `cand_ml_indicators` | pre-fix candidate subsets | 13 / 15 / 24 passed | 0 |
| `cand_rev_order` | pre-fix minimal reproducer | 6 failed, 8 passed | 1 |

`python3 -m py_compile tests/unit/ctrader/test_forward_test_flag_persistence.py` → OK.

## 6. Risks / residual risk

- The sanctioned full `tests/unit` run (orchestrated separately) is still
  required to confirm the 6 failures are gone in the full-suite ordering;
  this child could only run targeted subsets by constraint.
- The fix restores the *pre-stub* real modules. If a later test relies on
  the real `backtest.*` modules having been evicted by this file, behaviour
  could differ — the two other stub consumers
  (`tests/unit/ctrader/test_trendbar_scaling.py`,
  `tests/unit/strategies/test_canary_disable.py`) were run together with
  the victim and pass.
- `_PRE_STUB_BACKTEST_MODULES` is module-level state in a test file; it is
  cleared at each stub install and the file's stub install is idempotent.
- No OOM-kill occurred during any run; no run was retried past a failure.
