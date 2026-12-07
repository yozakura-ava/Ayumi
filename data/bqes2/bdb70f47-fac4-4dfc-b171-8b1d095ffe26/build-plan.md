# Build Plan — M1 XAUUSD pip-sizing fix + preamble verification hook

Card: bdb70f47-fac4-4dfc-b171-8b1d095ffe26
Branch: build/bdb70f47-pip-fix (worktree wt/bdb70f47-pip-fix, from origin/main dd421b37)

Binding spec: experiment-resourcing-plan.md §0 precondition 1 —
"XAUUSD pip-sizing fix performed and verified inside the run preamble
(XAUUSD results invalid otherwise)".

## Changes

### 1. src/forex_bot/strategies/session_range_mean_reversion.py
Ported the proven `srmr_plus._resolve_pip_size` pattern (already fixed
upstream; zero-touch on srmr_plus.py itself):

* `SessionRangeMRConfig.symbol: str | None = None` — mirrors
  `SRMRPlusConfig.symbol`.
* New `_resolve_pip_size(symbol, price)`:
  * symbol set → `utils.pip_value.pip_value_for_symbol` (XAUUSD/GOLD/XAU → 0.1).
  * no symbol, forex-range price (<50) → `DEFAULT_PIP` (legacy behavior,
    zero drift for existing forex deployments).
  * no symbol, gold/silver-range price (>=50) → **raise ValueError** naming
    the migration (set `SessionRangeMRConfig.symbol`) — the exact
    srmr_plus behavior. The old heuristic silently returned the JPY pip
    (0.01) for ~2000-priced gold, corrupting every XAUUSD result.
* `_pip_value_for_price` retained as a DeprecationWarning shim with legacy
  return values preserved (price>=50 → 0.01, else 0.0001) for importers.
  The internal `_DEFAULT_PIP`/`_JPY_PIP` module constants were replaced by
  imports from `utils.pip_value` (same values).
* `evaluate()` now resolves pip as:
  `config.pip_value if not None else _resolve_pip_size(config.symbol, latest.close)`
  — explicit `pip_value` still wins.

### 2. src/forex_bot/quant/experiment_ledger.py — fail-closed admission guard
* `RunPreambleError(ValueError)` — refusal exception.
* `verify_run_preamble(symbol, pip_size) -> float | None`:
  resolves the symbol via `pip_value_for_symbol` and requires the recorded
  `pip_size` to match. Unverified (pip_size=None) **precious-metal** runs
  (XAUUSD/GOLD/XAU/XAGUSD/SILVER/XAG) are REFUSED; any recorded-but-
  mismatched pip size is REFUSED for all symbols. Non-metal unverified
  symbols resolve and pass (spec scopes hard refusal to XAUUSD-class
  instruments). `symbol=None` → nothing to verify.
* `admit_run_row(row, *, symbol, pip_size)` — verifies BEFORE
  `_append_row`: a refused run raises with ZERO rows written. Admitted
  rows are annotated with `verified_pip_size` / `verified_symbol` so the
  upcoming M3 full ledger re-instantiation can check stated run conditions
  at read time (designed to compose: conditions checked at admission).
* `wrap()` gained optional `symbol`/`pip_size` kwargs; the
  attempt_started row is admitted through `admit_run_row` (fail-closed
  before the child process is spawned). Backward compatible.

### 3. src/forex_bot/quant/oos_gate.py
* `WalkForwardResults.pip_size: float | None = None` — the pip size the
  run states it used.
* `evaluate_oos_gate` calls `verify_run_preamble(wf_results.pair,
  wf_results.pip_size)` before ANY verdict (including the empty-windows
  early return). An unverified or mismatched XAUUSD/GOLD run raises
  `RunPreambleError` instead of emitting a verdict.

### 4. tests/unit/strategies/test_srmr_plus_pip.py (new)
29 tests: XAUUSD/GOLD/xauusd alias resolution (0.1) in BOTH strategies;
gold-range-without-symbol raises (both strategies, incl. through
`SessionRangeMeanReversionStrategy.evaluate`); JPY/forex regression
paths; `config.pip_value` override honored (evaluate-level, no raise);
preamble hook refuses unverified/mismatched XAUUSD runs (exception, zero
rows) and admits verified ones (row written with resolved pip size);
oos_gate refuses unverified/mismatched XAUUSD runs and emits verdicts for
verified/forex runs; both `_pip_value_for_price` shims emit
DeprecationWarning with legacy values.

## Behavior choices / deviations
* None against the envelope. srmr_plus.py and dsr_integration.py were NOT
  modified (zero-touch honored — no compile/lint issue required it).
* verify_run_preamble hard-refuses unverified runs only for precious-metal
  symbols (spec: "for XAUUSD an unverified or mismatched run is REFUSED");
  mismatched recorded pip sizes refuse for every symbol (fail-closed).
* Tests run via `scripts/run_test_scope.sh` single-file mode with
  `TEST_SCOPE_PY_PYTEST` pinned to the main checkout's venv (worktrees
  carry no .venv), `AYUMI_ROOT` pointed at the worktree.
