# Build Plan — Card d44d6e86 (amend-position verdict semantics + SL remediation)

Branch: `build/d44d6e86-amend-verdict` (cut from main @ 2e7e4f9b).
Worktree: `/home/ava-agent/projects/Ayumi/wt/d44d6e86-amend-verdict`.

## Scope

1. **Amend verdict (HIGH)** — `src/forex_bot/adapters/ctrader/broker_order_state.py`
   `SessionOrderApi.amend_position_sltp`: after the structural ack,
   register a pending-amend entry keyed by positionId
   (`_pending_amends`) and wait a bounded window
   (`error_event_wait`, default 2s) for a correlated
   `ProtoOAOrderErrorEvent` (payloadType 2132, carries `positionId`).
   `_handle_order_error_payload` correlates pending amends FIRST (the
   ack races the error event; without this the event was dropped and a
   rejected amend stayed 'accepted'). Rejection → verdict
   `status='rejected'`, `accepted=False`, additive `error_code` key.
   No event in the window → structural-ack `accepted` semantics
   preserved (never a fabricated rejection). Wire-send failure →
   rejected, `error_code=None`.
   `session_owner.amend_position` passes the verdict dict through
   unchanged (additive keys only) and logs `error_code`.

2. **TRADING_BAD_STOPS fallback (MEDIUM)** — `scripts/ops/remediate_position_sl.py`
   Pure planner `compute_fallback_sl(side, entry, ref, failed_sl,
   cap_bps)`: widened protective SL from ENTRY, buffer =
   max(2×--cap-bps, 2×failed-SL distance), CAPPED at 50 bps
   (`FALLBACK_MAX_WIDEN_BPS`); refused (None) if not protective vs
   current price or entry missing. `execute_amend_with_fallback`: on
   verdict `rejected` + `error_code=TRADING_BAD_STOPS`, retry EXACTLY
   ONCE with the fallback SL, then re-verify via `positions()` as
   today. Manual/notify plans print the fallback SL (`fallback_sl` /
   `fallback_basis`). Fail-closed stays: no close, no retry loop, no
   silent anything.

3. **SYMBOL_<id> placeholder (HIGH, ties to c85bf4e6)** —
   `resolve_symbol_row()` strips `SYMBOL_<id>` to the id with a loud
   warning; trendbar lookup uses the stripped id (never the raw
   placeholder, never a hardcoded name map). Placeholder + unresolvable
   price reference → typed `BrokerProtocolError` refusal naming the
   placeholder and pointing at the c85bf4e6 deploy — NOT an
   E_INTERNAL crash. After c85bf4e6 deploys, positions() carries real
   names and this is a no-op.

4. **FX staleness (MEDIUM)** — investigation only, documented in
   `handoff-notes.md`; NO feed code changes.

## Tests

`tests/unit/ctrader/test_amend_verdict_semantics.py` (new, 12 tests):
2132-after-ack → rejected+errorCode; no-2132 → accepted preserved;
unrelated-position 2132 does not reject; wire failure → rejected;
session_owner IPC envelope carries error_code (injected `amend_fn`
seam); fallback planner widening/cap/refusals; one-shot retry then
server-truth verify; refused fallback sends nothing; non-BAD_STOPS
rejection triggers no fallback; placeholder strip + typed refusal.

Run: `TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest
bash scripts/run_test_scope.sh tests/unit/ctrader/test_amend_verdict_semantics.py`
plus adjacent `tests/test_ctrader_amend.py`,
`tests/test_remediate_position_sl.py`,
`tests/unit/ctrader_broker/test_session_owner.py`.
Full suite FORBIDDEN per card.

## Constraints honored

- Fence: only the listed files touched.
- Built on main 2e7e4f9b; no rebase on c85bf4e6; no merge/deploy/restart;
  no live cTrader wire; no feed code changes.
