# BUILD postmortem — gone ladder position

- Card: `7cb01439-4ac9-4dfe-af64-c63284975581`
- Defect: ladder positions without an order-event fill were absent from the adapter reconcile candidate set.
- Fix: explicit ladder/rehydration registration into the adapter; reconcile requires two consecutive successful absent open-set reads, resets on presence, emits one warning-level surfacing line, and dispatches the existing `on_position_closed` path.
- Re-derived facts: `broker_feed_adapter.py:_reconcile_once` iterated `_tracked_positions`; fill handlers at `_dispatch_order_event` seeded that map; engine ladder registration could proceed independently. `d2f41ceb` is downstream and does not cover this gap.

## Guard matrix

| New test | Guard | Defect run (temporarily changed `< 2` to `< 1`) | Restored run |
|---|---|---|---|
| `test_two_absent_reads_surface_terminal_once_and_stop_retry` | AC2 terminal only after two reads; AC4 one position-id warning/no later surfacing | **RED**, rc=1, 2 failed; first absent surfaced immediately | **GREEN**, 2 passed |
| `test_absent_then_present_resets_terminal_streak` | AC3 transient absence is fail-closed and presence resets streak | **RED**, rc=1, 2 failed | **GREEN**, 2 passed |
| `test_unknown_read_resets_absence_streak` | AC3 UNKNOWN/unproven read resets absence streak | **RED**, 1 failed / 3 passed | **GREEN**, 1 passed |
| `test_restored_managed_ladder_position_seeds_reconcile_identity` | restored managed legs seed adapter tracking | **RED**, 1 failed / 3 passed | **GREEN**, 1 passed |

Defect run command: `pytest tests/test_ladder_gone_position_not_retried.py -q -p no:cacheprovider`.
Restored verification command: same command.

## Verification

Scoped required command: `/home/ava-agent/projects/Ayumi/.venv/bin/python -m pytest tests/test_ladder_gone_position_not_retried.py tests/test_ladder_reconcile_unit_units.py -q -p no:cacheprovider` — **11 passed**.
`git diff --check` — clean.

BUILD-METADATA
- resolvedModel: unknown
- final_tip: 3af63995afcd6aee5f7b9ea765971f7099cf90c0
- branch: build/7cb01439-gone-position
- scope: broker adapter + forward engine + focused regression test
- full suite: not run (Craig-gated)
