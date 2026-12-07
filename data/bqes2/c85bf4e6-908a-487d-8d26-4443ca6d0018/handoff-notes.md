# Handoff notes — card c85bf4e6 (symbol catalog repair ids 1/2/4)

Branch: `build/c85bf4e6-symbol-catalog` (cut from main 2e7e4f9b).
Files changed:
- `src/forex_bot/adapters/ctrader/account_state.py` (repair contract,
  supplemental batched details fetch, INFO diagnostic, pure seam
  `_extract_position_symbol_ids`)
- `tests/unit/adapters/ctrader/test_symbol_catalog_repair.py`
- `data/bqes2/c85bf4e6-908a-487d-8d26-4443ca6d0018/**` (this dir)

## What changed, behaviorally
- A SymbolByIdRes proving name-only (lotSize=0) is now a SUCCESSFUL
  repair → real symbol name, no `SYMBOL_<id>` placeholder, no
  exhaustion. The bcb6b232 loud "name proven but lotSize missing"
  warning still fires every time and volume stays on the legacy
  /100_000 scale (lot never silently guessed).
- Reconcile-position symbolIds absent from the light-list catalog get
  ONE extra batched ProtoOASymbolByIdReq per poll (fix 4).
- New INFO line per successful catalog fetch:
  `symbol catalog: account=<id> entries=<N> lot_unproven=<M>`.

## Post-deploy journal verification (Ava)
1. Confirm the INFO line appears on the demo-roster engine sessions
   (`grep 'symbol catalog: account=46877902'` and `49738376`), note
   `entries`/`lot_unproven` values.
2. AC: ZERO new `missing from symbol catalog` warnings for accounts
   46877902 / 49738376 after deploy.
3. AC: ZERO new `symbol repair: exhausted` lines for symbolId 1/2/4.
4. If `lot_unproven > 0` persists for ids 1/2/4, expect the
   `lotSize missing` warning — that is the KNOWN demo shape, scale
   falls back to /100_000 loud, NOT a regression.
5. RESIDUAL RISK / evidence path: if ids 1/2/4 STILL warn
   `missing from symbol catalog` post-deploy, that means
   ProtoOASymbolByIdRes returns NOTHING (no entry) for those ids —
   i.e. the root cause is deeper than name-only strictness and needs
   live wire instrumentation (dump the raw SymbolByIdRes payload on
   the demo session). The INFO diagnostic line is the designed
   evidence path for that branch: compare `entries` against the feed
   resolver's attach-time list (ids 1,2,4,41,22395,22397).
6. Volume notional caution: positions on lot-unproven ids still use
   the legacy /100_000 scale (loud warning). Do not treat notional
   values for those positions as broker-authoritative until a config
   `symbol_id_map` (e.g. `4:USDJPY:100000`) or a lot-proving server
   response is in place.

## Verification performed
`bash scripts/run_test_scope.sh tests/unit/adapters/ctrader/
test_symbol_catalog_repair.py` → 28 passed; adjacent
`test_account_state_lot_size.py` → 5 passed. Full suite NOT run
(forbidden: known pre-existing failures not ours).
