# Rework 2 guard evidence

Card: `7cb01439-4ac9-4dfe-af64-c63284975581`

## Defect-first guard runs

- `test_unknown_read_resets_absence_streak`: temporarily removed UNKNOWN streak reset; **RED**, 1 failed / 3 passed (the third absent read terminalized immediately after the UNKNOWN read).
- `test_restored_managed_ladder_position_seeds_reconcile_identity`: temporarily removed the already-managed seed call; **RED**, 1 failed / 3 passed (adapter track calls remained empty).

The temporary defects were restored immediately after each run.

## Restored verification

`/home/ava-agent/projects/Ayumi/.venv/bin/python -m pytest tests/test_ladder_gone_position_not_retried.py tests/test_ladder_reconcile_unit_units.py -q -p no:cacheprovider`

**11 passed**. `git diff --check` clean.
