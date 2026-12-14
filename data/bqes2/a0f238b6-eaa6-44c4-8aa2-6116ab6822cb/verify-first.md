# Verify-first

- `LadderController._drive_one_locked` (`ladder.py:1395-1496`) drove the pending rung and, after a failed close rolled back `pending_slice` (~1818), re-entered `evaluate_rung` on every tick.
- The two-absent-read path in `BrokerSpotFeed._reconcile_once` (`broker_feed_adapter.py:1600-1676`) was not the guard on the ladder drive. `reconcile_volumes` (`ladder.py:950-1005`) retained restored state behind the 600s `LADDER_ABSENT_DROP_BOUND_S`, while pending slice normalization was deferred. The 97s run could not reach that timer, and the retry loop had no inter-read suspension.
- The repair uses a persisted consecutive full-coverage read counter: first absence suspends tick driving; second drops the state. A present read resets it. Bounded retry is zero after the first absence and terminal by the second read (<60s at the live cadence).
