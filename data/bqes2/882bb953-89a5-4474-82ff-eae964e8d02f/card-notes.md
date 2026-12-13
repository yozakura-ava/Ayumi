# [BUILD][AYUMI][LIVE] F: Per-tick position read with no client / no row reads as 'closed broker-side externally' - make it UNKNOWN fail closed

## What
Second fail-open path, distinct from card A. The PER-TICK position accessor treats 'no position row' as 'position closed': `BrokerSpotFeed.reconcile_positions` returns `[]` when its client is None (client cleared on link loss), `_live_position_volume` served 0.0 on any missing pid from a 'successful' read, and ladder.py then cancelled the pending slice leg and dropped the ladder state as 'closed broker-side externally' — killing exit management (SL moves / partial closes) for positions still open at the broker. Preflight already has the typed empty-read gate (`_read_positions_typed` / `_classify_positions_read`); the per-tick path had none.

Fix (built): `_live_position_volume` in forward_test_engine.py now classifies the read before serving broker truth. A client-None empty reply (`_classify_positions_read` → disconnect) or a feed reporting not-connected is UNKNOWN: returns None so the ladder fails closed (no leg cancelled, no state dropped, no close row), one WARNING per position per outage, cleared on the next valid read. A connected missing-pid read still returns 0.0 broker truth, byte-identical to today's genuine-close behavior. Gate A untouched. Recovery resume + periodic readopt re-adoption (card C seam) pinned by test.

## Acceptance Criteria
- AC1: builder path confirmed — BrokerSpotFeed.reconcile_positions returns [] with `_client` None (broker_feed_adapter.py reconcile_positions, client-None guard); engine `_live_position_volume` previously returned 0.0 for a missing pid on any non-raising read. Ledger close-row question belongs to the 45a59ecd inventory card.
- AC2: a failed, absent or None-client read on the per-tick path is UNKNOWN — no leg cancelled, no ladder state dropped, no close row, one WARNING per position per outage; ladder logic resumes on the next valid read.
- AC3: a genuine zero-volume verdict on a connected read still drops and cancels exactly as today (regression test).
- AC4: unknown is never served as 0.0 at the accessor — caller audit: `rg -n _live_position_volume src tests` (exit 0): one definition in forward_test_engine._setup_ladder wired as LadderController positions_accessor; remaining matches are the StatePersistence.reconcile_positions risk family and test doubles, none consume the accessor output as 0.0. `_gate_row_reader` already fails closed on empty/failed reads, unchanged.
- AC5: targeted pytest on touched + adjacent feed/adopt test files green; full suite is Craig-gated — not run.
- DELEGATION SCOPE NOTE: the footer amendment (AC6, sl_position_sizer None-volume guard) is outside this delegation's named scope and was not built; flagged on-card for dispatch.

## allowed_files
- src/forex_bot/adapters/ctrader/broker_feed_adapter.py
- src/forex_bot/adapters/ctrader/forward_test_engine.py
- src/forex_bot/adapters/ctrader/ladder.py
- tests/test_per_tick_position_read_unknown.py
- data/build-checklists/882bb953-89a5-4474-82ff-eae964e8d02f.json
- data/bqes2/882bb953-89a5-4474-82ff-eae964e8d02f/**

## Verification
- TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest bash scripts/run_test_scope.sh tests/test_per_tick_position_read_unknown.py tests/unit/ctrader_broker/test_ladder_slice_fill_confirmation.py tests/unit/ctrader_broker/test_ladder_selfheal_empty_read.py tests/unit/adapters/ctrader/test_ladder_readopt_untracked.py tests/test_broker_feed_reconcile_positions.py tests/test_forward_test_engine_preflight_gate.py tests/test_ladder_slice_symbol.py tests/unit/adapters/ctrader/test_far_tp_gate_1e954c2e.py tests/unit/adapters/ctrader/test_ladder_amend_wrong_side_backoff.py
- rg -n _live_position_volume src tests (caller audit, AC4)

## Estimate: 2 SP, BQES-SH lane.
