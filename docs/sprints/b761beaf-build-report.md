# Build report — card b761beaf: broker IPC order surface LIMIT+SL

Branch: `build/b761beaf-limit-sl-orders` (base main@94301da4) · Worktree: `/home/<user>/projects/Ayumi-wt-b761beaf` · Builder: tsubaki r1 · Date: 2026-11-20

## Deliverables (all implemented)

### A1 — client gate + LIMIT (`adapters/ctrader/broker_feed_adapter.py`)
- Module-level `_PROTO_ORDER_TYPE_NAMES` (1..6) + `_order_type_name()` resolver: plain-int SDK enums (`ProtoOAOrderType.MARKET == 1`, `hasattr(...,'name') == False` — verified) resolve via the wire-value map FIRST; enum `.name` and raw strings as fallbacks. This is the incident root-cause fix: the old `getattr(order_type,'name',str(...))` gate turned MARKET (int 1) into `"1"` and refused EVERY order.
- `new_order` now supports MARKET + LIMIT. LIMIT requires `price > 0` else REJECTED `broker_limit_price_required`. Unsupported types (STOP etc.) → REJECTED `broker_order_type_unsupported: <name>` (ERROR, loud).
- params: `"type": "market"|"limit"`, limit adds `"price"`. Naked-order gate byte-identical (sl/tp required, `broker_naked_order_forbidden`). `_make_order` maps via the resolved canonical name (LIMIT → `OrderType.LIMIT`).

### A2 — broker pass-through (`ctrader_broker/service.py::duck_order_submit`)
- Type validated ∈ {market, limit} (else `BrokerBadRequestError` = E_BAD_REQUEST); limit requires positive numeric price; `price=float(...)` forwarded into session-fn kwargs; `otype` passed positionally to the session fn. Import extended with `BrokerBadRequestError`.

### A3 — IPC validation (`ctrader_broker/session_owner.py::submit_order`)
- Open-action branch validates type ∈ {market, limit} + positive price for limit, raising `BrokerBadRequestError`. All pre-existing checks unchanged.

### A4 — session order API (NEW `adapters/ctrader/broker_order_state.py`)
- `SessionOrderApi(session, account_id)` — duck-typed session, zero credentials, RULE #1 honored (rides the session passed in; `ctrader_broker` stays adapter-import-free, `test_failclosed.py` green).
- symbolId via `ProtoOASymbolsListReq` round-trip (`session.send` + `Protobuf.extract`), cached name→id dict, `on_reconnect()` invalidation + lazy re-resolve; tests use the `_symbol_ids` override seam.
- `ProtoOANewOrderReq`: orderType/tradeSide resolved via `ProtoOAOrderType.Value(...)` (plain-int safe), volume `int(round(lots*100_000))`, `limitPrice`/`stopLoss`/`takeProfit` ×10**5, `comment[:100]`, `clientOrderId=f"bk-{uuid4().hex[:12]}"`.
- Correlation: `register_message_handler(2126 EXECUTION)` + `(2132 ORDER_ERROR)`; pending map clientOrderId→(Event, result-ref); fallback matches a SOLE in-flight order (logged) — proven pattern from `execution_event_handler.py`.
- `ORDER_FILLED` resolved BY NAME at import (verified `ProtoOAExecutionType.Value("ORDER_FILLED") == 3`; the brief's guess of 2 is ORDER_ACCEPTED). filled_price = position.price/deal.executionPrice ÷10**5, else None (never fabricated).
- Send-flow: send ack/timeout/errback all mean "await execution event"; unresolved after timeout → `{"status":"submitted","accepted":True,"reason":"indeterminate_no_execution_event"}` (ce6de98d semantics). Handler-registration failures RAISE (fail loud). Naked orders refused here too (owner ruling holds at every tier).
- Callback fan-out: `register_order_callback("on_order_filled"|"on_order_rejected", cb)`; every terminal event fires `(SimpleNamespace(order_id, position_id, filled_price), payload)`.
- `adapters/ctrader/session.py`: ~15-line lazy delegation (`send_order`, `register_order_callback`) → `SessionOrderApi(self, self._account_id)`.
- `ctrader_broker/session_owner.py::_attach_feed_source`: guarded `register_order_callback` wiring of `emit_order_filled`/`emit_order_rejected` + one INFO line (runs on every successful connect; independent of feed attach).

### B (AC2) — refusal counters (`forward_test_engine.py`)
- `_process_live_outcome` terminal branch (REJECTED/CANCELLED/NOT_CONNECTED) additionally bumps `signals_rejected` (comment cites card b761beaf AC2) — B5 periodic line now shows broker refusals.
- `_execute_signal_live`: `signal.volume = volume_lots` (C2: real size on the record) + INFO `"Live order dispatch: %s %.2f lots %s @ %.5f type=%s sl=%s tp=%s"`.

### C1 — engine order-type selection (`forward_test_engine.py`)
- `order_type = ProtoOAOrderType.LIMIT if signal.entry_price else ProtoOAOrderType.MARKET`; `price=` forwarded only for LIMIT (OpenApiSpotFeed + BrokerSpotFeed both accept the kw — verified). Roster dc-rsi grid = priced-limit entries; MARKET stays fallback. No sizing math change (C2 evidence-only per brief).

### C3 (AC3-1) — strict pairing (`adapters/ctrader/signal_adapter.py`)
- Strategy WITHOUT truthy `symbols` → ZERO adapters + ERROR `"cTraderLiveAdapter: strategies without declared symbols NOT paired (fail-closed): %s"`. Never pair all-symbols (the USDJPY-on-EURUSD sl_dist=0.1 mispair root).

### C3-2 audit finding (asked for explicitly)
**`run_wave5_paper_demo.py` did NOT set `strategy.symbols`** — `_NamedStrategy` was an identity wrapper carrying only `name` + `evaluate`; neither `_build_strategies` (legacy) nor `_build_strategies_roster` declared symbols. Under the new strict pairing every roster strategy would have silently paired to nothing. FIXED: `_NamedStrategy` now takes `symbols`; legacy builder passes `[SYMBOL]` (XAUUSD, per its own docstring "All staged candidates are M15 XAUUSD"); roster builder passes each entry's own `symbol` from the roster yaml.

### C4 (AC3-3) — stats hardening (`signal_engine/signal_stats.py`)
- `SignalStatsRecorder.__init__` + `_append_line`: parent-resolve/mkdir wrapped in `try/except OSError` → CRITICAL once with the path, recorder stays alive, every append retries the prep (deleted-CWD incident: `Path.resolve()`/getcwd raise FileNotFoundError [Errno 2]). Module `logger` added. HeartbeatRecorder intentionally untouched (small-diff directive).

## Tests (HR5 targeted, .venv interpreter, from worktree root)

New/extended:
1. `tests/unit/ctrader_broker/test_feed_order_ipc.py` — +3: limit+price forwarded to session fn via real IPC; limit-without-price → E_BAD_REQUEST; type=stop → E_BAD_REQUEST.
2. `tests/unit/ctrader_broker/test_broker_feed_limit.py` (NEW, 6): raw int 1 → MARKET accepted (incident regression); LIMIT enum member AND raw int 2 → limit params+price; limit w/o price → `broker_limit_price_required`; STOP int 3 → `broker_order_type_unsupported: STOP`; naked limit → `broker_naked_order_forbidden`.
3. `tests/unit/ctrader_broker/test_session_order_api.py` (NEW, 11): market req (orderType==1, volume==lots×100_000, sl/tp ×10**5); limit (orderType==2, limitPrice); SymbolsList round-trip + cache; unknown symbol fails loud; naked forbidden; handler registration (2126+2132); execution filled → filled verdict + on_order_filled; order error → rejected + on_order_rejected; foreign-coid with >1 pending ignored.
4. `tests/e2e/test_forward_test_live_execution_outcomes.py` — +3: REJECTED bumps `signals_rejected`; NOT_CONNECTED bumps it; FILLED does not.
5. `tests/unit/ctrader/test_live_adapter_pairing.py` (NEW, 3): no-symbols → zero adapters + ERROR; declared → exactly that symbol; mixed roster → only undeclared named.
6. `tests/unit/test_signal_stats_cwd_hardening.py` (NEW, 3): constructor survives patched `Path.resolve` OSError + CRITICAL logged; appends retry + survive; recorder recovers once prep stops failing.

Verification stdout (real tail, consolidated touched-scope run — 27 files, `bash scripts/run_test_scope.sh <files> --quiet` with `TEST_SCOPE_PY_PYTEST=/home/<user>/projects/Ayumi/.venv/bin/python -m pytest`):

```
1 failed, 303 passed, 97 warnings in 57.79s
FAILED tests/unit/test_blend_runner_signal_stats_wiring.py::test_on_fill_records_outcome_line
```

Sub-runs (all real): new unit tests `21 passed in 3.40s`; IPC+failclosed+outcomes `46 passed in 23.42s`; multi_symbol `16 passed`; store_auth_gate `10 passed`; neighbors (session_owner/session_feed/account_method/emit_tick/ipc_protocol/amend/tp_sl/timeout/broker_transport/execution_event_race/broker_feed_glue/stats_fail_reset/stats_retry/heartbeat/signal_stats/price_sanity/strategy_id) all green. `test_failclosed.py` PASSES — RULE #1 import discipline intact.

## Deviations (with reasons)

1. **ORDER_ERROR payload type = 2132, not 2151.** Brief said "EXECUTION=2126, ORDER_ERROR=2151"; the SDK truth is `PROTO_OA_ORDER_ERROR_EVENT = 2132` (2151 is `PROTO_OA_GET_CTID_PROFILE_BY_TOKEN_REQ`). Registered 2126+2132; `test_failclosed`-style grep discipline unaffected.
2. **ORDER_FILLED = 3** (brief guessed "2?"). Verified and resolved by name at import per the brief's instruction.
3. **`send_order` signature** is Python-legal form `send_order(symbol, side, type="market", volume_lots=0.0, *, price, sl, tp, comment, timeout)` — the brief's sketch put a required param after a defaulted one; duck_order_submit's positional call order (symbol, side, TYPE, VOLUME) is preserved.
4. **Naked gate in SessionOrderApi** (raises ValueError) — non-negotiable #4 "fail-loud everywhere"; BrokerSpotFeed's gate kept byte-identical as instructed.
5. **Test-drift corrections inside the touched scope** (each verified identical-at-base via `git show 94301da4:`):
   - `test_multi_symbol_engine.py::test_strategy_without_symbols_attr_creates_all` pinned the OLD permissive pairing — rewritten to the new fail-closed contract (+ separate ERROR-log test).
   - `test_multi_symbol_engine.py::test_invalid_tf_rejected` expected AssertionError; engine deliberately raises ValueError (documented in-engine: asserts die under `python -O`). Test aligned.
   - `test_store_auth_credential_gate.py` stubs returned a 3-tuple for `_build_strategies_roster`, which has returned a 4-tuple at base since card 2079fe09. Stubs aligned.

## Pre-existing failures NOT fixed (out of card scope — reported, never silently skipped)

1. **`test_blend_runner_signal_stats_wiring.py::test_on_fill_records_outcome_line`** — `[FINDING]` candidate: `blend_runner.on_fill` → `src/forex_bot/forward_test/blend_runner.py:980` calls `_persistence.save(sizer)` unconditionally; with the test's own `state_path: "/dev/null"`, `state_persistence._atomic_write` does `tempfile.mkstemp(dir='/dev')` → PermissionError [Errno 13] on this host. Files untouched by this card; needs a writable-parent guard or save-skip in blend_runner/state_persistence.
2. **`test_demo_roster_entry.py::test_real_wednesday_roster_loads`** — live roster config `config/engines/slot-a/demo-roster.yaml` says `transport: broker` (CB1 cutover, already at base 94301da4) while the test asserts `"direct"`. Config/test drift; the correct assertion depends on owner intent for the live config — left untouched.

## Open questions
- None blocking. C2 was evidence-only per the brief (no sizing math touched).

## Commit
`feat(broker): IPC limit+SL order surface + gate int-enum fix + B5 refusal counters (card b761beaf)` — includes brief + this report.

---

# r2 — REWORK iteration (Rin r1 verdict; builder tsubaki)

Rin r1 verdict **REWORK** (1 HIGH, 1 MEDIUM, LOW-1/2/3 optional-same-pass, LOW-4 skip): artifact `docs/sprints/b761beaf-rin-verdict.md` (untracked by design); executable probe `/tmp/rin_b761_probe.py`. All r1 findings addressed per the rework instructions; LOW-4 skipped as directed.

## Fixes

### HIGH-1 — terminal-only order resolution (`src/forex_bot/adapters/ctrader/broker_order_state.py`)
`_handle_execution_payload` restructured to the `execution_event_handler.py` contract: ONLY terminal events resolve a pending entry (set `result` + pop + waiter wake + terminal callback).
- ORDER_ACCEPTED(2) / ORDER_PARTIAL_FILL(11) are PROGRESS: update last-known state on the still-registered entry (`accepted=True`, `partial_fill`, `filled_volume`, `last_exec_type`, `last_position_id`, `last_price`) — no waiter wake, no pop, no terminal callbacks, no early `submitted` verdict.
- Terminal handler pops the entry UNDER THE LOCK **before** `event.set()`, so a duplicate terminal event finds no entry and cannot double-fire callbacks.
- `send_order` now blocks through progress events until the terminal event (LIMIT lifecycle: ACCEPTED→FILLED resolves `filled`); no terminal event within `timeout` → indeterminate verdict as before. Timeout path now re-checks `entry["result"]` under the lock first, so a terminal event racing the timeout returns its real verdict (closes rin INFO-2 in the never-fabricates direction).
- Regression tests (`test_session_order_api.py`, rin's probe pattern + real SDK enums): ACCEPTED→FILLED fires `on_order_filled` exactly once and returns the filled verdict; PARTIAL→PARTIAL→FILLED fires once (last partial volume kept on the entry); ACCEPTED→ORDER_ERROR(2132) fires `on_order_rejected` once; duplicate FILLED ignored (no double-fire).

### MEDIUM-1 — strict-pairing blast radius (`src/forex_bot/adapters/ctrader/forward_test_engine.py`)
Fixed at the engine composition point (covers ALL launchers without touching them) rather than per-launcher `symbols` declarations:
- New `ForwardTestEngine._default_fill_single_symbol_strategies()`, called in `_build_components` BEFORE `cTraderLiveAdapter` construction: SINGLE-symbol engines default-fill strategies lacking a truthy `.symbols` with the engine's one symbol (cannot mispair — exactly one symbol exists; read-only/`__slots__` attrs fall back to fail-closed with an ERROR log). Multi-symbol engines keep fail-closed (no fill — mispair root stays closed).
- `_evaluate_strategies`: no-adapter dead evaluation now logs a WARNING (was DEBUG), fired ONCE per (strategy, symbol) via `_warned_missing_adapters` — no per-bar spam.
- Launcher coverage: `run_live_session_range_gbpusd.py` (single SYMBOL), `launch_forward_test.py` + `launch_forward_test_preloaded.py` (single GBPUSD) — all three now evaluate their raw strategies live; `launch_blend_forward_test.py` subclasses `BlendForwardTestEngine(ForwardTestEngine)` → inherits the same fill for single-symbol slots; multi-symbol blends keep fail-closed by design.
- Regression tests (`test_multi_symbol_engine.py`): single-symbol engine + symbol-less strategy → `.symbols` filled + adapter created + `_evaluate_strategies` reaches `evaluate_and_trade`; multi-symbol engine + symbol-less strategy → no fill, zero adapters, exactly one WARNING across repeated evaluations.

### LOW-3 — naked-order refusal is request-class
`SessionOrderApi` raises `BrokerBadRequestError` (`ctrader_broker.errors`, `code="E_BAD_REQUEST"`) instead of bare `ValueError`; `ipc.py` maps `BrokerError.code` → wire envelope, so the refusal surfaces as E_BAD_REQUEST, not E_INTERNAL. Import direction adapters→ctrader_broker.errors is guard-safe (`test_failclosed` confines only the reverse). Test updated + asserts `.code == "E_BAD_REQUEST"`.

### LOW-2 — callback payload fidelity
`order_ns` now carries `status` (`"filled"`/`"rejected"`) and — for rejections — `reason` built from `errorCode + description` (never `str(proto)`) on BOTH the execution-event and order-error paths. `session_owner.emit_order_rejected` prefers `order.reason` over the raw payload argument; `emit_order_filled` status now reads `"filled"`. Tests: `test_session_owner.py` asserts the hub payload (`status="filled"` / reason passthrough); sequence tests assert `ns.status`/`ns.reason`.

### LOW-1 — reconnect wiring (hook existed → wired)
`SessionOrderApi.on_reconnect()` extended: clears the symbol cache AND sweeps pending entries — each in-flight order resolves indeterminate (`reason="indeterminate_connection_lost"`), waiters wake immediately instead of burning the timeout. Wired from the observable reconnect hook `cTraderSession._on_tcp_disconnected` (guarded, never masks the drop); docstring documents the belt-and-braces `session_owner` session-object drop. Tests: sweep semantics + waiter-wake verdict + hook wiring via a `cTraderSession` probe subclass.

### LOW-4 — skipped as directed
Order dispatch blocking the single-threaded broker loop is pre-existing (auth-check pattern) — NOT fixed; left for a follow-up `[DEBT]` card. INFO-1 (C1 LIMIT-at-entry breadth) also unchanged (documented design call); INFO-2 closed by the timeout re-check under HIGH-1.

## Files changed (r2)
- `src/forex_bot/adapters/ctrader/broker_order_state.py` (HIGH-1, LOW-1/2/3)
- `src/forex_bot/adapters/ctrader/forward_test_engine.py` (MEDIUM-1)
- `src/forex_bot/adapters/ctrader/session.py` (LOW-1 wiring)
- `src/forex_bot/ctrader_broker/session_owner.py` (LOW-2 consumption)
- `tests/unit/ctrader_broker/test_session_order_api.py` (+8: 4 sequence regressions, 2 reconnect, 1 wiring, naked test rewritten to E_BAD_REQUEST-class)
- `tests/e2e/test_multi_symbol_engine.py` (+4: single-symbol fill ×2, multi-symbol fail-closed, warn-once)
- `tests/unit/ctrader_broker/test_session_owner.py` (+2: emit payload fidelity)
- `docs/sprints/b761beaf-build-report.md` (this section)

## Verification (r2, real output)

Rin's probe pattern re-run as an r2 acceptance probe (ACCEPTED→PARTIAL→FILLED within the waiter window): `after ACCEPTED, send_order: still blocked (correct)` → `send_order returned: {'status': 'filled', 'position_id': 777, 'filled_price': 1.08551, ...}` → **PROBE VERDICT: CALLBACK FIRED (r2 contract holds)**. (Rin's original `/tmp/rin_b761_probe.py` demonstrates the r1 early-return bug: under r2 the waiter correctly blocks through ACCEPTED, so its FILLED fires only after the waiter's legitimate 5s timeout — superseded by the sequence tests + r2 probe.)

Scoped set (rin's list + LOW/MEDIUM surfaces), `bash scripts/run_test_scope.sh <14 files> --quiet` with `TEST_SCOPE_PY_PYTEST=/home/<user>/projects/Ayumi/.venv/bin/python -m pytest`:

```
156 passed, 18 warnings in 38.70s
```

(files: test_failclosed, test_broker_feed_limit, test_session_order_api, test_feed_order_ipc, test_session_owner, test_session_feed, test_ipc_protocol, test_account_method, test_emit_tick_json_safe, test_signal_stats_cwd_hardening, test_live_adapter_pairing, test_multi_symbol_engine, test_forward_test_live_execution_outcomes, test_store_auth_credential_gate — authoritative `test_failclosed.py` green; RULE #1 import discipline intact.)

## r2 deviations
1. **MEDIUM-1 fixed at the engine, not the launchers** — rin offered either; the task directive picked the engine composition point. Strict-pairing for multi-symbol engines is preserved unchanged (adapter ERROR + engine WARNING remain the loud failure).
2. **Timeout race (rin INFO-2)** now returns the terminal verdict instead of indeterminate when the event races the timeout — same never-fabricates contract, strictly less information loss.

# r3 — REWORK iteration (live smoke volume-scale fix; builder tsubaki)

Live smoke (orchestrator, real broker IPC) REJECTED a LIMIT+SL EURUSD order with wire reason `TRADING_BAD_VOLUME: Order volume = 10.00 is smaller than minimum allowed volume = 1000.00.` for volume_lots=0.01 — ProtoOA `volume` is cents-of-units (1/100 unit), not units: fixed `_LOT_VOLUME` 10**5 → 10**7 so wire = lots×10**7 (0.01 lots → 100_000 wire = 1000 real units ≥ broker min); no client-side min validation added (broker is authoritative).
