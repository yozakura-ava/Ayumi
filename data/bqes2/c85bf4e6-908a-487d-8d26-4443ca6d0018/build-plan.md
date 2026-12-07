# Build plan — card c85bf4e6 (symbol catalog repair for ids 1/2/4, gate-A root blocker)

Diagnosed root cause (Reina-approved fix plan, implemented verbatim):
live journal (broker PID 3920165, main 2e7e4f9b, accounts 46877902 /
49738376) shows `symbolId=1/2/4 missing from symbol catalog` every
reconcile poll, then `symbol repair: exhausted ... after 2 attempt(s)`.
The feed resolver on the SAME sessions resolved ids 1/2/4 at attach
(journal 22:06:58/22:07:04), so the ids exist on the wire. Card bcb6b232
already established the (name, 0) proven-for-name catalog contract, but
`_repair_symbol_by_id` was left strict (requires name AND lot): a
SymbolByIdRes that proves the name while the demo server omits lotSize
returns None → exhaustion → SYMBOL_<id> placeholder → gate A E2 defer.

## Changes
1. `account_state._repair_symbol_by_id` — return `(name, 0)` when the
   SymbolByIdRes entry proves the NAME with lotSize 0. The DEBUG line
   is kept (extended to state the c85bf4e6 contract). Return None only
   on genuine absence / nameless entry. Raises on wire trouble
   unchanged.
2. `_make_symbol_repair_fn` — no signature change; cached entries may
   be `(name, 0)`; exhaustion fires only on genuine miss. Docstring
   lookup-order note updated.
3. `_parse_one_position` — one-line change only: a successful repair
   result now always becomes `catalog_entry` (previously only when the
   lot was proven). This routes the (name, 0) repair through the
   EXISTING bcb6b232 loud lot-missing warning; scaling logic unchanged
   (`catalog_entry[1]` still only used when truthy → legacy /100_000).
4. `account_state._fetch_symbol_catalog` — new keyword-only
   `extra_ids` param: symbolIds observed on the reconcile positions
   (extracted by the new pure-function seam
   `_extract_position_symbol_ids` before parsing) that are ABSENT from
   the light-list catalog join the SAME batched
   `ProtoOASymbolByIdReq` details round-trip (one supplemental second
   chance per poll). Fail-closed raises unchanged.
5. One INFO diagnostic per successful catalog fetch:
   `symbol catalog: account=%d entries=%d lot_unproven=%d` — the
   post-deploy journal evidence path.
6. `broker_order_state` / `forward_test_engine` — NO behavioral edits
   (verified: order lot gate untouched; gate A E2 keys only on
   `SYMBOL_` prefix, which disappears once real names flow).

## Tests
`tests/unit/adapters/ctrader/test_symbol_catalog_repair.py` (existing
fake-client DESCRIPTOR seam): name-only repair success (real name, no
exhaustion, bcb6b232 lot-missing warning, legacy scale), absent-id
batched details fetch resolving without any repair send, INFO
diagnostic line exactly once per fetch, genuinely-nameless id still
exhausts loud + placeholder, lot-proven upgrade path intact. Existing
exhaustion tests re-pointed at the nameless id (name-only proof is now
a success by design). 28 pass.

## Out of scope / not done
No merge, no deploy, no service restart, no new cTrader wire sessions
(single session slot held by live broker).
