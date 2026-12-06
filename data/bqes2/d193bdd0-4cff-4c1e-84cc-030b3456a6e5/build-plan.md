# Build plan — card d193bdd0: symbol_id_map as a BrokerConfig key

## Estimate
1.5 SP (config field + parser move + plumbing + tests; 3 allowed files).

## Behaviour choice
The optional symbol_id_map hook becomes a first-class `BrokerConfig`
field (`symbol_id_map: dict[int, tuple[str, int]] | None = None`).
Resolution order at composition:
1. Explicit `BrokerConfig(symbol_id_map=...)` wins.
2. Unset field → documented `AYUMI_SYMBOL_ID_MAP` env FALLBACK
   (`from_env` populates the field from it; `build_components` also
   falls back for directly-constructed configs).
3. Both absent → hook disabled (current behaviour).

`AYUMI_SYMBOL_ID_MAP` semantics unchanged — existing deployments keep
working (HR55). No credential files touched.

## Changes
- `src/forex_bot/ctrader_broker/config.py`: add `SYMBOL_ID_MAP_ENV`,
  move the loud triple parser here as `parse_symbol_id_map` (stdlib-only
  preserved: logging is stdlib), add `BrokerConfig.symbol_id_map`,
  `from_env` applies env fallback. NOTE: the `/home/<user>` literal in
  scripts/run_test_scope.sh:143 belongs to card 2708b12c — untouched
  here (worked around via `CPU_GUARD_SCRIPT` env).
- `src/forex_bot/ctrader_broker/service.py`: `_parse_symbol_id_map` is
  now a back-compat alias to the config parser; `build_components`
  prefers `config.symbol_id_map`, env fallback only when unset.
- `tests/unit/adapters/ctrader/test_symbol_catalog_repair.py`: new
  `TestBrokerConfigSymbolIdMap` class covering from_env fallback
  (valid / unset / malformed), explicit-field preservation, and
  service-alias parity. Existing env-parse tests unchanged and green.

## Verification
`bash scripts/run_test_scope.sh tests/unit/adapters/ctrader/test_symbol_catalog_repair.py`
→ 24 passed (see test-output.txt). Grep proof: verification-grep.txt.
No merge, no workboard writes, no service restart.
