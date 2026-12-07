# Build plan — card bcb6b232 (symbol-catalog name resolution)

Root cause (owner-approved): `_fetch_symbol_catalog` (account_state.py)
only recorded catalog entries when lotSize was truthy; the demo server's
light `ProtoOASymbolsListRes` carries name+symbolId but no lotSize for FX
ids → ids never entered the catalog → strict per-id repair also failed →
`SYMBOL_<id>` placeholder → ladder gate A E2 fail-closed
(`e2_unknown_placeholder`).

## Changes
1. `account_state._fetch_symbol_catalog` — light-list loop: keep an entry
   whenever the NAME is proven, even with lot 0 → stores `(name, 0)`;
   lot-missing ids still go to the details round-trip. Detail loop:
   store whenever the name is proven → upgrades `(name, 0)` to
   `(name, lot)`. Tuple contract unchanged.
2. `_parse_one_position` — new LOUD warning when `catalog_entry[0]` is
   proven but `catalog_entry[1]` is 0 (evidence class: name proven, lot
   unproven) so the legacy `/100_000` scale fallback is never silent.
   Scaling itself UNCHANGED (`catalog_entry[1]` only when truthy).
3. `_repair_symbol_by_id` / repair closure — UNCHANGED (strict name AND
   lot); preserves `test_symbol_catalog_repair.py` contract.
4. `broker_order_state` — UNCHANGED: its `_symbol_lots` gate is an order
   lot gate (must stay strict); `resolved` name map already fills
   regardless of lot.
5. `forward_test_engine` — VERIFIED, no edit: gate A E2 only checks
   `symbol.startswith("SYMBOL_")`; real names now flow through the
   reconcile path and pass. No other fail-closed branch keys on
   name-proven symbols.

## (e) un-batch broker_order_state details request — NOT KEPT
Cannot prove improvement without live demo wire evidence; the batched
`ProtoOASymbolByIdReq` is wire-valid, and per-id requests increase
round-trips (risk, no proven benefit). account_state's catalog path now
resolves names without any details round-trip succeeding anyway.

## Tests (new file tests/unit/adapters/test_symbol_catalog_resolution.py)
Same DESCRIPTOR-dispatch fake-client seam as
test_symbol_catalog_repair.py. Covers: real name resolution for ids
1/2/4, no placeholder warning, genuinely-unknown id stays SYMBOL_<id> +
loud warning, legacy scale + loud lot-missing warning for (name, 0),
details-round-trip lot upgrade (0.77 lots case).
