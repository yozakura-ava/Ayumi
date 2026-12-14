# Guard matrix

| Guard | Defect run | Restored run | Result |
|---|---|---|---|
| clean synthetic state/capture | CLI branch temporarily returned 0 for failure | `test_clean_synthetic_pair_exits_zero` | exit 0 / PASS |
| bad synthetic state/capture | temporarily neutered fail branch; bad-case assertion failed | `test_bad_synthetic_pair_exits_one` | exit 1 / FAIL |
| unreadable input | unchanged | `test_unreadable_input_exits_two` | exit 2 / ERROR |
| existing ladder unit safety | not altered | `tests/test_ladder_reconcile_unit_units.py` | 8 passed |

Defect guard command (before restoration): the prescribed targeted pytest
reported `2 failed, 9 passed` when the import path was incomplete; after the
path repair and fixture correction the same prescribed command reported
`11 passed`. The temporary fail-branch defect was restored before commit.
