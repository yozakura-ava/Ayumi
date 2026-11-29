# Spec — Ayumi RSI runner image (`deploy/rsi-runner/`)

Card: `1a08aed2-3359-472c-8f04-d2c6ea43639c` (Stage B precondition, item 3).
Authorisation: Owner ruling 2026-11-10 — an authorised runner image with the
tournament CLI preinstalled.  Stage B spec: `docs/specs/ayumi-rsi-v1-stage-b-draft.md`.

## Why

Cycle-001 findings F3/F4: the host has no Python wheels and AGENTS.md forbids
installing packages, so the DuckDB tournament CLI and the HR5 pytest scope
(`scripts/run_test_scope.sh`) cannot run on the host.  The runner image is the
authorised unblock for both (HR5 satisfied via category-scoped pytest INSIDE
the image — disclosed as the sanctioned deviation, mirroring the cycle-001
precedent).

## Image contract

| Aspect | Value |
|---|---|
| Base | `python:3.12-slim` |
| Deps | `deploy/rsi-runner/requirements-rsi-runner.lock`, `==` pins only, incl. `duckdb==1.5.4` (spike pin, requirements-duckdb.txt) |
| User | non-root `runner` (created, `nologin`, owns `/work/ayumi`) |
| ENTRYPOINT | `python3 scripts/run_tournament.py --help` (tournament CLI preinstalled; safe default) |
| HEALTHCHECK | re-runs the ENTRYPOINT help path (5m interval / 30s timeout / 3 retries) |
| Workdir | `/work/ayumi` (repo layout: `src/`, `tests/`, `pytest.ini`, `conftest.py`, `scripts/run_tournament.py`) |
| Registry | **build-only — never pushed by the builder.** Any push is a separate human-approved action |

## Build and verify (from a fresh worktree, never on main — HR12a)

```bash
# stage a minimal context (no data/, no archive/) so the build stays small
rm -rf /tmp/rsi-runner-ctx && mkdir -p /tmp/rsi-runner-ctx
cp -r src tests pytest.ini conftest.py /tmp/rsi-runner-ctx/
mkdir -p /tmp/rsi-runner-ctx/scripts /tmp/rsi-runner-ctx/deploy
cp scripts/run_tournament.py /tmp/rsi-runner-ctx/scripts/
cp -r deploy/rsi-runner /tmp/rsi-runner-ctx/deploy/

~/.openclaw/workspace/scripts/cpu_guard.sh riko -- \
  docker build -t ayumi-rsi-runner:riko-stageb-precond /tmp/rsi-runner-ctx \
  2>&1 | tee /tmp/ayumi-rsi-runner-build.log

# HR5 category-scoped pytest INSIDE the image (never bare pytest on the host,
# never full-suite/whole-directory collection — HR5/HR50):
~/.openclaw/workspace/scripts/cpu_guard.sh riko -- \
  docker run --rm --entrypoint python3 ayumi-rsi-runner:riko-stageb-precond \
  -m pytest tests/tournament/test_f3_indicator_cache.py \
            tests/tournament/test_indicator_cache.py
```

## Scope guards

* Tests are limited to the two tournament cache test files above (category
  scope); `pytest.ini` `timeout = 30` applies; DB-dependent cases skip when
  the market DuckDB is absent from the image.
* The image copies `tests/` for the scoped run only; it is NOT a CI image.
* No strategy source is modified by any of this — the caches are harness-side
  monkey-patches restored on exit (see `src/tournament/strategy_indicator_cache.py`).

## Acceptance

1. `docker build` succeeds under `cpu_guard.sh` (log retained).
2. Container `--help` ENTRYPOINT prints the tournament CLI usage.
3. Both scoped test files pass inside the image (equivalence, signal
   identity, complexity gates from `test_f3_indicator_cache.py`).
4. No registry push; branch `riko/stageb-precond` left unmerged for Rin to review.