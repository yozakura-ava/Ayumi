# Handoff notes — card bcb6b232 (for Ava / post-deploy verification)

Branch: build/bcb6b232-symbol-catalog (worktree wt/bcb6b232-symbol-catalog)
Source commit: c7755d92 · Evidence commit: 619ed441
NOT merged. No services restarted. No config/package changes.

## Post-deploy journal verification (after merging + service restart by owner)
Check `journalctl --user -u ayumi-ctrader-broker.service` (and
`ayumi-demo-roster.service`):

1. ABSENT (regression fixed): `missing from symbol catalog` lines naming
   symbolId=1/2/4 (EURUSD/GBPUSD/USDJPY). Any residual hit = a genuinely
   unknown id (keep — that path must stay loud).
2. ABSENT: `symbol repair: exhausted for symbolId=1|2|4` lines — the
   catalog now carries the names, so repair should not even engage for
   these ids.
3. EXPECTED (new, loud, by design): `Reconcile: symbolId=<id> name
   '<SYM>' proven but lotSize missing (account=<acct>) — using legacy
   /100000 volume scale ...` — one per parsed position on a lot-unproven
   id. Its presence proves name resolution works and flags that volume
   scaling still rides the legacy path until the server proves lotSize.
   If notional/lots look wrong for a symbol, this is the line to grep.
4. Gate A: `ladder gate: GRANTED pid=...` count should rise from 0 and
   `e2_unknown_placeholder` DEFERRED reasons should stop for the 12
   tracked positions; positions should become managed.
5. broker_order_state unchanged — send-order lot gate behavior identical
   (`wire lot size unresolved` refusal for lot-unproven symbols remains
   fail-closed by design).

## Kept / not kept
(e) un-batching broker_order_state details request: NOT KEPT — no way to
prove live benefit without demo wire evidence; account_state now resolves
names independent of the details round-trip, so the batched request stays.

## Not touched (out of manifest, reported only)
- tests/unit/adapters/ctrader/test_symbol_catalog_repair.py (left green: 24 passed)
- broker_order_state.py, forward_test_engine.py (verified, no edit needed)
- .venv symlink in the worktree is gitignored (test runner convenience only).
