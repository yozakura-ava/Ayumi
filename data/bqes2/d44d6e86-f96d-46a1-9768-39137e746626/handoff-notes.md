# Handoff Notes — Card d44d6e86 (2026-12-07)

## Incident reconstruction (T0 22:05:18Z, broker PID 3911850)

Journal (`journalctl`, broker PID 3911850), all at 22:05:18,769:

```
SessionOrderApi: order-error payload payloadType=2132 ... positionId=309032215
  errorCode=TRADING_BAD_STOPS description=New SL for SELL position should be
  >= current ASK price. current ASK: 1.29999, SL: 1.29961
SessionOrderApi: AmendPositionSLTP acked for position_id=309032215
  tag=amend-309032215-698ef7 response=ProtoMessage — verdict submitted
amend-position handled: position_id=309032215 status=submitted sl=1.299615 tp=1.29362
```

The 2132 rejection (intended SL 1.299615 below the current ASK 1.29999)
arrived in the SAME millisecond window as the structural ack but was
dropped by the old correlation (no `_pending`/`_pending_closes` match for
an amend), so the caller saw `accepted`. The position stayed naked until
Ava set SL 1.30051 by hand (server-verified 22:10Z). This build fixes
exactly that: post-ack bounded wait + positionId correlation →
`status='rejected'`, `error_code='TRADING_BAD_STOPS'`, and the
remediation script now retries once with a widened (capped) protective SL.

Note the incident also proves the retry would have worked: the rejection
message itself states the protective rule (SL ≥ current ASK for SELL) —
entry+buffer widening from 1.29971 clears 1.29999 at 40 bps.

## Item 4 — FX staleness / roster flaps at weekly open (investigation only)

Facts (21:55–22:11Z window):

- **41 × `BROKER FEED DISCONNECTED` CRITICAL** from the demo-roster
  processes (`ayumi-demo-roster` PID 3911959, `ayumi-demo-roster-49738376`
  PID 3911962) between 22:01:09 and ~22:03:08 — a flap loop with ~6–15 s
  cadence. Each flap logs "in-flight orders failed closed; ticks stall
  until re-subscribe; no direct-connect fallback exists (RULE #1)".
- The trading broker session (3911850) was degraded well before the
  flaps: 22:04:11 a trendbar fetch produced a stack trace through
  `session_trendbars_fn` with "catalog refresh 2.000s (fetch #2)" —
  the quote/trendbar path was already starved at weekly open.
- 22:06:51 the owned session dropped (`subscribed → disconnected`,
  ownership released) and PID 3920165 rebuilt: reconnect at 22:06:52,
  `subscribed` to 6 symbols at 22:06:58, "spot subscription live" at
  22:06:58 and again 22:07:04.
- **After the "live" subscription, FX stayed stale for the whole
  window**: Tick-receipt lines 22:07:22 → 22:10:30 consistently report
  crypto flowing (BTCUSD/ETHUSD, 40–80 receipts/30s) while
  `stale=['EURUSD','GBPUSD','USDJPY','XAUUSD']` every interval. The
  feed-hub also churned subscriptions (clients cid=3..16 subscribed and
  immediately "dropped (subscriptions cleared)" 22:07:04–22:07:29).

Reading: this is NOT a reconnect-machinery failure — reconnects and
re-subscribes succeed — it is weekly-open FX liquidity warmup: the
broker serves crypto ticks but no FX ticks, while the layer reports the
subscription "live", so every consumer sees a silently stale FX price
and the remediation path can compute a ref_price from a minutes-old M1
close (exactly the condition that made the 22:05:18 SL look protective
against a 2-minute-old price while ASK had moved to 1.29999).

**One recommendation:** gate remediation (and any protective-side check)
on trendbar FRESHNESS, not subscription liveness — `current_price_
reference` should refuse when the last M1 close is older than a few
minutes at weekly open (typed refusal, "FX feed stale at open —
re-run after liquidity warmup or supply a fresh ref_price"), instead of
trusting `spot subscription live`. Re-subscribe churn adds nothing here;
freshness-gating the ref_price closes the actual hole. (No feed code
changed on this card — investigation only, per fence.)

## Post-deploy verification steps

1. Deploy this branch (merge + broker restart owned by Reina/Ava — NOT
   this build).
2. Trigger an amend on a disposable position (or replay the watchdog
   path) and confirm in broker logs:
   `AMEND-ERROR correlated — position_id=... errorCode=TRADING_BAD_STOPS`
   and the IPC reply carrying `status='rejected'`, `error_code`.
3. Run
   `python3 scripts/ops/remediate_position_sl.py --position-id <id> --mode manual`
   against a naked position and confirm the plan JSON now includes
   `fallback_sl`/`fallback_basis` and, with `--mode auto` (armed),
   exactly two `amend-position` IPC calls on a BAD_STOPS rejection with
   server-truth verification after the retry.
4. Confirm a `SYMBOL_<id>` row produces the loud warning + stripped-id
   lookup (or the typed refusal when the price reference is
   unresolvable) — and after c85bf4e6 deploys, that placeholder handling
   is a no-op.

## Residual risks

- The 2s post-ack window is a heuristic; a 2132 arriving later than 2s
  after the ack still upgrades nothing (structural-ack accepted stands).
  Mitigated by the existing contract: callers re-verify via
  `positions()`; the remediation script always re-verifies.
- `positions()` server-truth re-verify can race a just-accepted amend
  (SL not yet reflected) — pre-existing behavior, unchanged.
- Freshness-gating of ref_price (item-4 recommendation) is NOT
  implemented here — follow-up card.
- c85bf4e6 (real ledger symbols) is still unmerged; until it deploys,
  placeholder-symbol remediation fails closed (typed) by design.

## r1 resolution (rin REQUEST_CHANGES, 2026-12-07)

- **M1 (2132 misattribution):** descriptor inspection FIRST —
  `ProtoOAOrderErrorEvent` = payloadType, ctidTraderAccountId, errorCode,
  orderId, positionId, description; NO clientMsgId, and the amend send
  (`ProtoOAAmendPositionSLTPReq`) carries positionId only, with the
  SessionClient-generated clientMsgId not echoed on the error event. No
  amend-unique wire identity exists → tightened attribution: the event is
  attributed to the pending amend ONLY when no other in-flight intent can
  claim it (pending open-order entry via `_match_pending`, or a pending
  close for the same positionId — those fall through to normal
  correlation). Residual ambiguity documented in-code: a second concurrent
  amend on the SAME position is indistinguishable, mitigated structurally
  by the single `_pending_amends[pid]` slot. Regression tests: close-claim,
  order-claim, and no-competitor-still-rejects.
- **M2 (reconnect sweep):** `on_reconnect()` now sweeps `_pending_amends`
  FAIL-CLOSED — in-flight amend verdicts resolve `rejected` /
  `error_code="CONNECTION_LOST"` (never accepted, waiter wakes
  immediately, map emptied so a post-reconnect 2132 cannot be consumed by
  a stale entry). Deliberately stricter than orders/closes
  (`indeterminate_connection_lost`, submitted/accepted) because an
  unknown amend fate must never read as accepted. Regression test:
  `test_on_reconnect_sweeps_pending_amend_fail_closed`.
- Scoped tests: 54 passed (4 files, run_test_scope.sh); full suite NOT run.

## rin-r2 resolution — reconnect race closed (atomic section + generation fence)

Rin r2 MEDIUM: `on_reconnect()` released `_lock` after the orders/closes
sweep and re-acquired it to sweep `_pending_amends` — an amend landing in
that gap could outlive the reconnect. Fixed with BOTH mechanisms (both
small, same locking style):

1. **Atomic lock section** — the amend capture/clear moved INTO the same
   `with self._lock:` section as the orders/closes sweep. No gap remains
   between the sweeps.
2. **Generation fence** (`self._reconnect_gen`) — the atomic section alone
   could not catch an amend sent BEFORE the reconnect that registers only
   AFTER the sweep ran (the broader residual window). `amend_position_sltp`
   snapshots the generation before the wire send and, at registration
   (under the lock), fail-closes immediately with
   `error_code="CONNECTION_LOST"` if the generation moved. The fence bump
   happens inside the same atomic section. CONNECTION_LOST fail-closed
   verdict semantics unchanged (caller re-verifies via `positions()`).

Regression tests (tests/unit/ctrader/test_amend_verdict_semantics.py):
- `test_on_reconnect_sweeps_amend_registered_in_sweep_section` — lock-hook
  pins the atomic single-section sweep;
- `test_amend_in_flight_across_reconnect_fenced_fail_closed` — REAL-path
  proof the race is closed: amend send blocked mid-wire, reconnect fires,
  ack returns → verdict rejected/CONNECTION_LOST, no stale registration.
  Verified this test FAILS on the pre-fix code (git stash check) and the
  full scoped set passes post-fix.

Scoped tests: 56 passed (4 files, run_test_scope.sh); full suite NOT run.
No merge/deploy/restart; main untouched. Fence files respected.
