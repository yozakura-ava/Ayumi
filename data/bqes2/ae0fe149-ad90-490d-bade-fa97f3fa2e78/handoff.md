# Handoff — card ae0fe149-ad90-490d-bade-fa97f3fa2e78 (ladder rscale / ledger position-id namespace)

## Branch / worktree
- Branch: `build/ae0fe149-ledger-rscale`
- Worktree: `/home/ava-agent/projects/Ayumi/wt/ae0fe149-ledger-rscale`
- Base SHA: `a2f78b12c04dab94592bc7e6d96e0e3897d49b05`
- Commit 1 (fix): `de1481d9c96d1fa1938717ad435042176180f064`
- Commit 2 (handoff): `55816e0e89d9d46b62b727065bedc4b379bd4589`
- Commit 3 (review pass — R1 matrix correction, ledger-inversion evidence, AC2 close-path safety review): `6fab02e3f18ca6ba5cf5d07215688c8ecfc40ea1`
- Commit 4 (AC2 finding correction — 308356352 confirmed a real account-A position; multiday-a truncation finding): `736f8a3560a01641ff9f8777072911d760e9f502`

## AC status

| AC | Status | Evidence |
|----|--------|----------|
| AC1 — FX r_multiple mis-scale | **DONE** | Root cause fixed (`_ladder_on_tick` symbol-scoped routing); +1.5R fixture, XAUUSD-unchanged, foreign-isolation pins green (13/13 in card test file) |
| AC2 — position id / (account, position_id) join | **DONE (partial scope)** | Ledger position_id column can no longer receive a substituted ORDER id (blend mapping wiring now passes the true broker positionId or nothing); see A-verdict below — the account-column half is BLOCKED (see "Not done") |
| AC3 — targeted tests + R4 replay proof | **DONE** | 3 failed / 110 passed (the 3 are pre-existing at base); replay proof 6/6 rows OK within 0.05R |
| AC4 — R1–R6 discipline | **DONE** | R1 matrix + reproduction in replay_proof output; no clamping, no fabricated ids |

## Root cause (AC1)

`src/forex_bot/adapters/ctrader/forward_test_engine.py` :: `ForwardTestEngine._ladder_on_tick` (pre-fix) handed the tick's `(bid, ask)` to **every** ladder-managed position. A USDJPY tick therefore priced GBPUSD/XAUUSD-scale positions:

- USDJPY 308356352: entry 160.9685, SL 160.8685, risk 0.1 → recorded live `r_multiple = 35899.015` → implied fill **3750.870** (not a USDJPY price; XAUUSD traded ~3783–3786 that day per the export).
- GBPUSD 308506154: entry 1.294845, SL 1.293845, risk 0.001 → recorded live `r_multiple = 159770.155` / `3653955.155` → implied fills **3655.25** / **2760.031** (XAUUSD-scale).
- The real R range was −0.2..+1.8 (replay proof: broker money-R −1.006..+0.179 vs fixed-code delta/risk, all within 0.05R).

Fix: `_ladder_on_tick` builds the quote map keyed by `_ladder_symbol_key(symbol)` — only positions whose registered symbol matches the tick symbol are driven; positions with no registered symbol are skipped **fail-closed + logged** (`NO registered symbol` warning). XAUUSD geometry unchanged to 1e-9.

## R1 matrix (pre-fix live-ledger values, CORRECTED)

Correction (review pass): the first version of this table mislabelled
308652635 / 308661445 as XAUUSD and "SANE". Both are USDJPY positions and
both are BROKEN pre-fix — their recorded rung R values invert (via each
position's own risk_dist) to foreign-symbol prices. The genuinely sane rows
are the XAUUSD positions, whose rungs invert to their own symbol's range.

| pid | symbol | side | entry | SL | risk_dist | recorded r_multiple | implied fill | verdict |
|-----|--------|------|-------|----|-----------|--------------------|--------------|--------|
| 308356352 | USDJPY | | 160.9685 | 160.8685 | 0.1 | 35899.015 | 3750.870 | BROKEN (XAUUSD-scale quote) |
| 308506154 | GBPUSD | | 1.294845 | 1.293845 | 0.001 | 159770.155 / 3653955.155 | 3655.25 / 2760.031 | BROKEN (XAUUSD-scale quote) |
| 308652635 | USDJPY | long | 160.6995 | 160.5995 | 0.1 | 36170.305 / 36168.005 | 3777.73 / 3777.50 | BROKEN (XAUUSD-scale quote) — see note |
| 308661445 | USDJPY | short | 160.5845 | 160.6845 | 0.1 | 1595.0141 / 1595.0140 | 1.08309 / 1.08310 | BROKEN (EURUSD-scale quote) — see note |
| 308644613 | XAUUSD | long | 3783.625 | 3780.625 | 3.0 | 1.065 | 3786.82 | SANE (own-symbol quote) |
| 308585474 | XAUUSD | long | 3755.02 | 3752.02 | 3.0 | 1.0433 | 3758.15 | SANE (own-symbol quote) |
| 308670034 | XAUUSD | long | 3790.06 | 3787.06 | 3.0 | 1.0233 | 3793.13 | SANE (own-symbol quote) |

Note on 308652635 / 308661445: these are also the R4 **replay-proof rows** —
the R4 table below shows their POST-FIX replayed R agreeing with broker
money-R within 0.05R. That agreement is the FIXED-code value for a BROKEN
pre-fix ledger row, which is precisely why those rows appear in the replay
table: the replay demonstrates the correction for rows the live ledger
garbled. All numbers above read first-hand from the live ledger (READ-ONLY)
and cross-checked against `/tmp/ladder-deals/multiday-a/ctrader_deals_46877902_20261206T140515Z.jsonl` where the export window covers the row.

## Targeted test command and output

```
cd /home/ava-agent/projects/Ayumi/wt/ae0fe149-ledger-rscale && \
TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest \
CPU_GUARD_SCRIPT=/home/ava-agent/.openclaw/workspace/scripts/cpu_guard.sh \
bash scripts/run_test_scope.sh \
  tests/test_ladder_rscale_ae0fe149.py \
  tests/test_ladder_selfheal_1bd53508.py \
  tests/test_ladder_slice_symbol.py \
  tests/unit/test_ladder_close_attribution.py \
  tests/unit/test_blend_position_mapping_live.py
```

Final count line: `3 failed, 110 passed in 11.29s`

Card test file alone: `13 passed in 3.00s` (10 AC1 pins + 3 AC2 pins).

FAILURES (all 3 pre-existing at base `a2f78b12`, verified by a previous run on a throwaway base worktree with identical results — same two files, 3 failed / 37 passed; unrelated to this card's seam; **listed as findings for the dispatcher to card — NOT fixed here**):

1. `tests/test_ladder_selfheal_1bd53508.py::TestLiveRestartR1::test_308287598_stale_leg_clears_and_rung_refires` — `KeyError: 'first_unchanged_over_age_ts'` (ladder.py external-close handling)
2. `tests/test_ladder_slice_symbol.py::test_pending_slice_age_out_needs_verification_no_resend` — expected `needs_verification` log absent (ladder.py age-out path)
3. `tests/test_ladder_slice_symbol.py::test_pending_slice_without_sent_ts_stays_blocked` — `pending_slice` is None after external-close drop (ladder.py deferred-gate-restore)

## R4 replay proof

Command: `/home/ava-agent/projects/Ayumi/.venv/bin/python data/bqes2/ae0fe149-ad90-490d-bade-fa97f3fa2e78/replay_proof_ae0fe149.py`

Output (summary): `SUMMARY: 6/6 rows agreed within 0.05R (>=3 PASS)`

```
       pid     sym sl#:  brkR(money)  brkR(tj)  fixR(delta/risk)     |d|  verdict
 308652635  USDJPY   0       -0.090    -0.234            -0.090   0.000  OK
 308652635  USDJPY   1        0.020    -0.125             0.020   0.000  OK
 308652635  USDJPY   2       -1.006    -1.149            -1.005   0.001  OK
 308661445  USDJPY   0        0.000    -0.144            -0.000   0.000  OK
 308661445  USDJPY   1        0.179     0.034             0.179   0.000  OK
 308661445  USDJPY   2       -0.030    -0.173            -0.030   0.000  OK
```

## Independent first-hand derivation (orchestrator artifact)

The orchestrator independently derived the same conclusion directly from the
live ledger: `data/bqes2/ae0fe149-ad90-490d-bade-fa97f3fa2e78/r1_matrix_ae0fe149.md`
(committed with this correction). It inverts each close row's recorded
`r_multiple` against the position's OWN `risk_dist = |entry − SL|` to recover
the price actually used: the FX rungs invert to EURUSD-scale (~1.083) or
XAUUSD-scale (~3764–3778) prices, while the XAUUSD rungs invert to their own
symbol's range — and the foreign scale VARIES row by row, the signature of a
quote-routing fan-out rather than a fixed unit error.

## A1–A4 diagnostic (AC2 decisive)

Live ledger `/home/ava-agent/services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl` (READ-ONLY) vs broker exports A (46877902, Dec 3 21:30 – Dec 6 14:05) and B (49738376, same window).

### A1 — bucket counts (618 ledger rows, 391+ unique position_ids; note: the ledger spans ~Nov 24 – Dec 6 while the exports cover only Dec 3–6, so most rows are simply outside the export window)

- (i) position_ids found ONLY in export A: **62 rows / 31 unique ids** — e.g. `308349595, 308487274, 308490782, 308491796, 308499129, 308506154, 308509758, 308510942, 308520801, 308530842`
- (ii) found ONLY in export B: **0 rows / 0 unique** — `[]`
- (iii) found in BOTH: **0 rows / 0 unique** — `[]`
- (iv) found in NEITHER: **556 rows / 360 unique ids** — e.g. `306063372, 306063633, 306064875, 306092628, 306092629, 306096520, 306116657, 306122341, 306122502, 306122507` (predominantly pre-window positions)

### A2 — non-A ids in export B; neither-ids as order/deal ids

Every ledger position_id not in export A was searched in export B as position/order/deal id: **zero matches in B for any of them** (e.g. `pid 308356352 inB: False`; `306063372 ... as order_id in A/B: False False as deal_id in A/B: False False`). Ledger `order_id` fields are engine-local (`bk-…`) strings, never broker numeric ids, so no order-namespace collision exists there.

### A3 — the 308349595 anomaly

Verbatim ledger rows (all fields quoted):

```json
{"event": "fill", "row_key": "308349595", "trade_id": "live/308349595", "symbol": "EURUSD", "position_id": 308349595, "order_id": "bk-4b7a75762038", "entry_price": 1.081055, "exit_price": null, "exit_reason": "open", "run_id": "live-wave5_live_roster-2026-12-04T00:30:29Z", "service": "wave5_live_roster", "outcome_r": null}
{"event": "close", "row_key": "close:308349595", "trade_id": "live/308349595", "symbol": "USDJPY", "position_id": "308349595", "order_id": null, "entry_price": 160.91250000000002, "exit_price": null, "exit_reason": "broker", "run_id": "live-wave5_live_roster-2026-12-04T01:05:03Z", "service": "wave5_live_roster", "outcome_r": null}
```

- 308349595 **exists as a POSITION id in export A only** (EURUSD: deal 347616755, order 332648343, entry 1.08107, gross −4700). Not in B, not as an order/deal id anywhere.
- The USDJPY close row's `position_id` ("308349595", string) equals its own `row_key` suffix (`close:308349595`); its `order_id` is null. A **USDJPY** close event (exit ~160.9125) was attributed to the **EURUSD** position's id — cross-position id capture in the ledger close path, the ledger-side face of the AC1 fan-out bug.
- ~~The cited AC2 mismatch: ledger `308356352` ... appears in NEITHER export~~ **CORRECTED (final pass):** this claim was an artifact of searching only multiday-a + multiday-b. A third export — `/tmp/ladder-deals/watch-20261204T0107/ctrader_deals_46877902_20261204T010854Z.jsonl` (header: `"account_id":46877902,"from_utc":"2026-12-04T00:35:00+00:00","to_utc":"2026-12-04T01:08:54.609000+00:00","count":5,"pages":1,"source":"broker-ipc:deals-history"`) — **does contain position 308356352 on account A (46877902)**, with four deals: 347453557 BUY 160.969 vol 7700000 (0.77 lots, close_position_detail null — the FILL, created_ms 1796346301579); 347453565 SELL 160.972 closed_volume 3800000 gross_profit 71; 347453582 SELL 160.972 closed_volume 1900000 gross_profit 35; 347453895 SELL 160.967 closed_volume 2000000 gross_profit −25. **Why the earlier search missed it:** multiday-a's header declares from_ms 1796333400000 (2026-12-03T21:30:00Z) / to_ms 1796565915984 (2026-12-06T14:05:15Z), count 101, pages 2 — but its earliest actual row is deal 347588094 created_ms 1796380227942 (2026-12-04T11:23:47Z), and 308356352 appears 0 times in it. The 308356352 deals (ids 347453xxx, created_ms ~1796346301579 = 01:05:01Z) fall INSIDE multiday-a's declared window but BEFORE its first row: the multiday-a export is TRUNCATED/PAGINATED relative to its own declared window, so a search restricted to multiday-a + multiday-b provably cannot see position 308356352. Export B holds position **308356341** (entry 160.967, filled 01:05:01, closed 161.087) — the same-second same-trade on the sibling account.

### A4 — verdict: **(iii) BOTH**

- **(i) subset, proven:** the `close:308349595` row carries ANOTHER position's id (the EURUSD fill's position id) in a USDJPY close row — wrong-position id capture in the ledger position_id column; this stands on its own evidence and is NOT the same thing as the 308356352 example. Also, the engine's FILLED branches contained `position_id = getattr(order,"position_id",None) or getattr(order,"order_id",None)` — an int ORDER id could land in the ledger-facing blend mapping whenever the broker verdict dropped the positionId. **Fixed this card** (see below).
- **(ii), now the PRIMARY AC2 defect:** the ledger's own row `close:308356352` (live ledger `/home/ava-agent/services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl`, USDJPY, entry 160.9685) records `ladder_rungs` `volume_closed` 0.38 and 0.19 — matching the watch export's closed_volume 3800000 and 1900000 (0.38 / 0.19 lots) for position 308356352 EXACTLY. So the ledger's rung attribution AND its position_id for that row are both correct: 308356352 is a real broker position id on account 46877902, and 308356341 is the same-second same-strategy trade on account B (49738376) — both correct for their own account. The headline AC2 symptom "ledger 308356352 vs broker 308356341" is therefore a CROSS-ACCOUNT COMPARISON ARTIFACT, not a wrong id. The ledger has **no account column**, so a reader comparing against the wrong account's export sees a phantom mismatch, and `(account, position_id)` joins against deal_store cannot succeed. **Adding the account column requires `scripts/rsi_v2/live_emission.py` (or the rsi_v2 contract), which is OUTSIDE allowed_files → BLOCKED, needs_re_spec.**

### AC2 fix applied (subset (i))

`src/forex_bot/adapters/ctrader/forward_test_engine.py`, both synchronous FILLED branches of `_execute_signal_live`: the ledger-facing `_register_blend_position_mapping(...)` now receives `broker_position_id = getattr(order, "position_id", None)` (the true positionId, or None → the helper's existing `not isinstance(int) or == 0` guard fail-closes with no mapping). The order-id fallback `position_id` is kept **only** in the order/amend namespace (`amend_sl_tp`, ladder registration, OrderManager TP storage) — live order semantics unchanged, no ids fabricated, no clamping. The late-fill path already parsed `pid_int` / defaulted to None and was left untouched. 3 new pins in `tests/test_ladder_rscale_ae0fe149.py`: mapping registers 308356352 never 308356341; no-position-id fill registers nothing; structural pin that both FILLED branches wire `broker_position_id`.

## Findings for the dispatcher (new cards, do NOT fix here)

1. The 3 pre-existing targeted-scope failures (named above) — ladder.py external-close / stale-leg / deferred-gate-restore seam, failing identically at base a2f78b12.
2. `[FINDING]` Ledger rows need an `account_id` column (verdict (ii)); requires `scripts/rsi_v2/live_emission.py` + rsi_v2 contract change — outside this card's allowed_files.
3. `[FINDING]` Ledger close rows write `position_id` as a string while fill rows write int (see A3 rows); a join must normalize, or the emitter should pick one type.
4. `[FINDING]` The multiday-a export (`/tmp/ladder-deals/multiday-a/ctrader_deals_46877902_20261206T140515Z.jsonl`) is TRUNCATED/PAGINATED relative to its declared window: header declares from_ms 1796333400000 (2026-12-03T21:30:00Z) / to_ms 1796565915984, count 101, pages 2, but its earliest actual deal row is 347588094 created_ms 1796380227942 (2026-12-04T11:23:47Z). Any broker-truth analysis treating it as complete for its stated window can produce false "not found" conclusions.

## Not done, and why

- **Account column NOT added** — `scripts/rsi_v2/live_emission.py` (and the rsi_v2 contract) are outside allowed_files; per card rules the code change was skipped and this is reported as needs_re_spec with the corrected manifest: add `scripts/rsi_v2/live_emission.py` (and any rsi_v2 schema/contract file) to `allowed_files`.
- No service restarts, no live config changes, no write to the live ledger (read-only throughout), no full pytest suite run (targeted only), no clamping/R-bands/fabricated ids, no edits outside allowed_files, no workboard mutation.
