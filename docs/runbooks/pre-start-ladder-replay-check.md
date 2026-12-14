# Pre-start ladder replay check

Before **every roster start** (including a restart), the deploy operator must
run the read-only ladder startup replay against the saved exit-plan state and
a fresh, account-scoped positions capture:

```bash
PYTHONPATH="$PWD/src:$PWD/src/forex_bot" \
  .venv/bin/python scripts/ops/ladder_reconcile_canary.py \
  --state /path/to/saved/ladder-state.json \
  --snapshot /path/to/fresh-positions-capture.json \
  --label <account-or-slot>
```

The **deploy operator/orchestrator** owns the capture, the command, and the
start decision. The command is a check only: it never contacts the broker,
closes a position, amends a stop/target, writes state, schedules a restart, or
starts a roster. Use synthetic fixtures for development and proof; never use
live state or captures outside the approved deploy procedure.

* Exit `0` (`CANARY PASS`) — replay changes nothing; the operator may continue
the normal roster-start procedure.
* Exit `1` (`CANARY FAIL`) — replay would act, confirm, drop, amend, or warn;
**refuse the roster start**. The orchestrator resolves the state/capture
mismatch and reruns the check.
* Exit `2` (`CANARY ERROR`) — the check could not run (for example, missing
files or unavailable ladder code); **refuse the roster start** and escalate to
the deploy operator.

Only after exit `0` may the orchestrator-owned deploy/restart procedure run.
This document names the deploy step; it does not schedule restarts.
