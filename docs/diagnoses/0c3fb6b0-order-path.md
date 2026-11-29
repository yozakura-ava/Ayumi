<!-- Provenance: copied verbatim from /home/<user>/.openclaw/workspace/data/bug-diagnoses/0c3fb6b0-677c-4983-a7d4-3b6a859921e7.md (card 7138e4c9) -->
# Bug diagnosis — card 0c3fb6b0 (broker IPC send-order timeouts, order path down)

Sweep run-1795204902-sweep, 2026-11-20 ~20:10Z. Author: Reina (orchestrator, claim token 6c716236).

## T0 evidence

- Roster journal: send-order submit failures every ~5min since ≥08:45Z today. TWO alternating modes:
  1. `BrokerUnavailableError: broker did not answer 'send-order' within timeout — failing loud`
  2. ~seconds later on retry: `BrokerProtocolError: wire lot size unresolved for 'USDJPY' — ProtoOASymbolsListRes gave no lotSize (fail-closed, no order sent)`
  B5 Periodic 20:02Z: traded=0 rejected=51 (rising), eval_errors=0, indeterminate=0.
- Broker service (PID 2351, up since 16:49:14Z OOM restart): active, 3 tasks, 65M, zero error/warn/traceback lines since 10:00Z.
- Live IPC probe (this sweep, 20:08Z, `BrokerClient(timeout_s=15)` from services/ayumi-engine):
  - `ping` → `{"pong": true, "connected": true}` — instant
  - `health` → healthy=true; checks session/token/ownership all true; session_state=subscribed; connection_manager fully_operational
  - `status` → account ACCT_SLOT_A, demo.ctraderapi.com:5035, token valid to 2026-12-18, reconnect attempt=0, ipc requests_served=1038 errors_served=55, subscribers=2, pending_order_routes=0
  - Broker journal shows feed `subscribe-feed` RPCs SUCCEEDING all day (client re-subscribes every ~5min) — same socket, same dispatch table.
- Broker journal shows NO `send-order routed` line EVER and no order-path errors — the submit dispatch never completes; the client-side timeout fires first.

## Root cause (named, evidence-backed)

The failure is NOT broker-process health, NOT IPC transport, NOT cTrader session auth. It is the
**order-submit round trip to the cTrader server**: `SessionOrderApi.submit` →
`_resolve_symbol_id`/`_ensure_symbol_lots` → `_fetch_symbol_catalog` (`ProtoOASymbolsListReq`,
broker_order_state.py:869-916). Two observed server-response behaviors:

1. **Symbols round-trip hang/no-answer** → broker's synchronous dispatch thread blocks in
   `_session.send(...)` past the IPC client timeout → roster sees BrokerUnavailableError; broker
   logs nothing (only success is logged). `send-order` requests DO reach the dispatch table
   (shape validation passes) but never return.
2. **Symbols response carries entries WITHOUT lotSize** → `_fetch_symbol_catalog` caches nothing
   (`sym_lot=0` → skipped) → `_ensure_symbol_lots` fail-closes with BrokerProtocolError on the
   next retry — which proves the round trip CAN return, just degraded (no lotSize).

Why the server returns a lot-less symbols list: the installed SDK's `ProtoOASymbolsListReq` has
no `includeSymbols` field (descriptor-verified in code comment), so the broker cannot request the
full-detail symbol list; the code comment asserts "plain ProtoOASymbolsListRes entries carry
lotSize either way" — that assumption no longer holds on demo.ctraderapi.com (server-side behavior
drift; coincides with the 11-19/11-20 restart churn). Every send-order therefore re-enters a
cold-cache loop: hang or lot-less response → fail-closed. `pending_order_routes=0` confirms no
order ever reached routing.

NOT the cause (refuted): broker event-loop stall (ping/health/status instant, 3 tasks, low CPU),
IPC backpressure (subscribe-feed succeeds on the same socket continuously), token/auth (valid to
Dec-18, session_state=subscribed, zero reconnects since 16:49Z), roster-side (signals fire, only
order submit fails).

## Fix direction (for builder — tsubaki)

1. Stop depending on per-order `ProtoOASymbolsListRes.lotSize`: wire a **static fallback lot-size
   table** for the strategy symbol set (FX majors 100_000, XAUUSD 100, XAGUSD 5_000 — values
   already documented in broker_order_state.py header) used ONLY when the wire response lacks
   lotSize for a KNOWN strategy symbol; keep fail-closed for unknown symbols. Log loudly when the
   fallback is used (evidence class preserved).
2. Pre-fetch/cache the symbol catalog ONCE at session wiring (startup + after reconnect), not
   lazily inside the synchronous send-order dispatch; bound the catalog round-trip so a hung
   symbols request can never hold the IPC dispatch thread past the client timeout (run the
   round-trip with its own short timeout and return E_NOT_CONNECTED-style transient error instead
   of blocking).
3. Optional hardening: refresh catalog after reconnect and on lot-size miss with a single retry.

## Next steps

- [ ] tsubaki build r1 on services/ayumi-engine (allowed paths: src/forex_bot/adapters/ctrader/, tests/unit/)
- [ ] Rin review → merge → single roster restart
- [ ] AC3 LIVE-WIRE: broker-routed order must FILL (or documented server refusal with reason code)
- [ ] Re-verify warmup-seed path on restart (no warmup=N/50 lines — regression check per card fences)

---

## ADDENDUM r2 (2026-11-20 ~22:0xZ, orchestrator Reina sweep run-1795212102 — closes Rin r1 MEDIUM-1)

r1 above named the SymbolsList round-trip degradation; the r2 build (commit f1ad9b71) proved a
SECOND layer and revised the root cause:

- Commit fb673915 (lot gate): the vendored SDK's `ProtoOASymbolsListReq` has NO `includeSymbols`
  field, so the demo server's `SymbolsListRes` is the LIGHT variant carrying NO usable `lotSize`.
  `_symbol_lots` stayed empty forever and EVERY send-order was refused instantly at the fail-closed
  lot gate ("wire lot size unresolved"; 51 rejections ↔ errors_served 0→52 exact match). Fix: ONE
  `ProtoOASymbolByIdReq` detail round-trip caches lotSize under both keys (name + symbolId);
  fail-closed preserved for unprovable symbols. The r1 "fix direction" items 1–2 (static fallback
  table / prefetch hardening) were superseded by this descriptor-verified fix.
- Commit f1ad9b71 (r2, order-surface prices): live-wire probes after the lot-gate fix reached the
  server and were refused TRADING_BAD_STOPS — this SDK generation's `NewOrderReq`
  stopLoss/takeProfit/limitPrice and ExecutionEvent/Position price are proto DOUBLE (descriptor-
  verified); the legacy ×10**5 scaling sent SL=108350.0 vs entry 1.09653. Fix: absolute floats
  sent; fill decode without ÷10^5. Spot events REMAIN ×10**5 (verified live 20:38:59Z).
- Fence nuance: post-restart roster (20:21:31Z) showed ZERO warmup=N/50 — seeding parity clean;
  the earlier warmup lines were the pre-seed process.

Resolution: live order path RESTORED — fill receipt bk-15ed3fc08482, position 305259568 @1.09634
open 3.15s + close 1.52s, flat. Scoped tests 148/0. Rin r1 verdict
(APPROVE_WITH_NOTES, 0 code MEDIUM): data/build-rin-reviews/0c3fb6b0-677c-4983-a7d4-3b6a859921e7-r1-verdict.md.
Follow-up LOWs carded as 7138e4c9 (incl. descriptor-pin price-type test).
