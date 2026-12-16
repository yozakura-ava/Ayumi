# BUILD-METADATA — card 3d6ed333 stop-width probe rework

- Branch: `tsubaki/stop-width-probe-rework-3d6ed333` (fresh worktree of Ayumi MAIN 6c891303; worktree /tmp/tsubaki-3d6ed333)
- Commits: see `git log` on the branch; every commit body carries `DELEG-REF: aa416d80-8099-4037-a474-2e81f605f895`
- DELEG-REF: aa416d80-8099-4037-a474-2e81f605f895
- Files changed (allowed_files only): `scripts/rsi_v2/stop_width_probe.py`, `tests/rsi_v2/test_stop_width_probe.py`
- Scoped tests: `TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest bash scripts/run_test_scope.sh tests/rsi_v2/test_stop_width_probe.py` → **34 passed** (worktrees carry no .venv; pinned to the main checkout's pytest). Full stdout: `scoped-test-stdout.txt`. NO full suite (Craig-gated).
- AC8 smoke: see `ac8-smoke-command.txt`. Wall clock **3m25s** (<10 min). Artifact at /tmp (repo data spot-check files untouched by the builder).
  - truncated: false (full IS window, no cap)
  - cost model: `Liora FTMO table via tournament.harness.cost_model_for('XAUUSD')`; every cell cost_modeled true
  - M15 bar span: 2024-09-06T02:00:00Z .. 2026-03-30T23:45:00Z — 36,350 bars, 18.757 months covered, coverage_ok true
  - baseline trades: long 36,321 / short 36,321 (gross exp −0.036 / −0.106; net −0.162 / −0.232); kz-adx family 1,969 trades (gross −0.175, net −0.300)
- Scope items delivered: (1) full window by default, truncated flag + report first line when capped; (2) costed via cost_model_for(SYMBOL), None refuses before any bar read; (3) span per cell from bars actually run, trades_per_month = n / months_covered; (4) coverage guard (+60d start / −7d end) with --allow-partial; (5) first-build behavior preserved (stop rules a/b, IS-only guard, --allow-burnt-oos, loop_target sourcing).
