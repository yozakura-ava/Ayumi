# Hermetic full run — one-command recipe (build host)

Card 14fea817-66db-4b4d-b34b-c618aa6e5f02 (child C, `e0bac18e-cc54-47ec-87a8-1ca0addcf73f`).
Companion to `docs/runbooks/ci-runbook.md` (CI semantics) and
`docs/runbooks/backtesting-strategy.md` (what the suite protects).

This runbook documents exactly ONE way to run the **full** `tests/unit` suite
hermetically on the build host, where the live `ayumi-cb3-collector` daemon is
running.

## The one command

Run from the repo root of a **git worktree** (never the canonical checkout —
the worktree has no gitignored runtime surfaces):

```bash
cd /home/ava-agent/projects/Ayumi/wt/14fea817 && \
  uptime && \
  awk 'BEGIN{getline l < "/proc/loadavg"; split(l,a," "); if (a[1] >= 4) { print "REFUSED: 1-min load " a[1] " >= 4 — wait for the load to drop"; exit 1 } }' && \
  AYUMI_TEST_HERMETIC=1 \
  TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest \
  CPU_GUARD_SCRIPT=/home/ava-agent/.openclaw/workspace/scripts/cpu_guard.sh \
  PYTEST_ADDOPTS="-p no:cacheprovider" \
  bash scripts/run_test_scope.sh --unit --timeout=300 --timeout-method=thread
```

### Why each part is there

| Part | Reason |
|---|---|
| `uptime` + `awk` load gate | Start **only** when the 1-minute load is **below 4**. The gate fails the chain loudly instead of starting a 6k-test run on top of an already-loaded host. |
| `AYUMI_TEST_HERMETIC=1` | The hermetic seam (child A). Relaxes ONLY the *other-process* live-collector `/proc` scan inside `data.backfill.ensure_no_live_collector`. The **in-process** guard (`AYUMI_COLLECTOR=1` in this process) stays fail-closed in every mode, and with the flag unset the guard is unchanged. See "Seam semantics" below. |
| `TEST_SCOPE_PY_PYTEST=…/.venv/bin/pytest` | `scripts/run_test_scope.sh` refuses to run without a **pytest console script**. A worktree carries no `.venv`, so the main checkout's venv is pinned explicitly. A bare `python3 -m pytest` is NOT used — where the ambient `python3` lacks pytest the run is a silent void with the exit masked. |
| `CPU_GUARD_SCRIPT=…/cpu_guard.sh` | The guard path. `scripts/run_test_scope.sh` invokes it itself (`bash "$GUARD" "$AGENT" -- pytest …`), so the full run is fenced: one concurrent build/test/lint per agent (flock), CPU quota + memory ceiling in a transient systemd scope outside the gateway cgroup. Without it the run is unfenced. |
| `PYTEST_ADDOPTS="-p no:cacheprovider"` | Keeps pytest from writing `.pytest_cache/` into the worktree. |
| `scripts/run_test_scope.sh --unit` | The scope runner. It owns the marker filter (`-m "not live"`), the `--tb=short` flag, and the guard invocation. `--timeout=300 --timeout-method=thread` matches the CI timeout semantics (CI: `--timeout=300 --timeout-method=thread`). |

`CPU_GUARD_AGENT` defaults to `tsubaki`; override it (`CPU_GUARD_AGENT=<id>`)
if another lane should own the lock.

### Exit codes (from `cpu_guard.sh`)

- `0` — the suite passed.
- the pytest exit status, propagated **verbatim** (a red suite reports as red).
- `75` — the guard's lock for this agent was already held; the suite did NOT run.
- `70` / `71` — guard-internal error / the resource fence could not be built; the
  suite did NOT run.

## Seam semantics (read before trusting a green run)

`AYUMI_TEST_HERMETIC=1` is a **test-only** seam, not a production switch:

- **Relaxed** under the flag: the `/proc` scan that detects *other* same-uid
  processes running with `AYUMI_COLLECTOR=1`. This is what lets a unit test
  exercise the legacy backfill path on a host where the collector daemon owns
  the shared cTrader feed.
- **Still fail-closed** under the flag: the in-process check
  (`AYUMI_COLLECTOR=1` in *this* process). A process that *is* the collector
  must always refuse the legacy backfill.
- **Unchanged** with the flag unset: `ensure_no_live_collector()` behaves
  exactly as it did before the seam.
- Test-side helper: `tests/conftest.py` exposes
  `hermetic_mode_enabled()`, `live_collector_pids()` and
  `skip_if_live_collector_present(reason)`. The skip helper is a **no-op
  without the flag**, so the default stays fail-closed — a live collector
  makes the test fail loudly rather than silently skip.

The collector daemon really is live on the build host (observed pid on the
build host during the child-C evidence run), which is why the flag is part of
the recipe rather than optional.

## House rules for this run

- **Logs go to `/tmp`, never into the repo `data/` tree.** The autouse
  `_guard_repo_data_writes` fixture fails any test whose run modified
  `<repo>/data/`, so writing a harness log into the repo turns every test into
  an ERROR at teardown (self-inflicted, not a real failure).
- The full `tests/unit` run is **orchestrated separately** from card work.
  Card-scoped work runs **targeted** suites only (`scripts/run_test_scope.sh
  <file>.py …`), never a directory-level pytest invocation.
- This recipe is the *local, hermetic* run. It is **not** the CI job: GitHub
  runners have no collector daemon, so CI never sets `AYUMI_TEST_HERMETIC`.

## Related

- `docs/runbooks/ci-runbook.md` — CI secrets/synthetic-ID rules, wait-for-CI
  discipline, and the CI-side ignore list discussed in
  `data/bqes2/14fea817-66db-4b4d-b34b-c618aa6e5f02/child-c/ci-unignore-report.md`.
- `data/bqes2/14fea817-66db-4b4d-b34b-c618aa6e5f02/child-a/evidence.md` — the
  seam implementation and its targeted proof.
- `data/bqes2/14fea817-66db-4b4d-b34b-c618aa6e5f02/child-b/evidence.md` — the
  `sweep_runner` order-dependence bisect and fix.
