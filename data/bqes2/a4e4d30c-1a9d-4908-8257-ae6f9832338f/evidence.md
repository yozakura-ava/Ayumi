# Lot-size evidence — symbolIds 1/2/4 (card a4e4d30c)

## Recorded static evidence (source of truth for this build)

Recorded catalog fixture `tests/unit/adapters/test_symbol_catalog_resolution.py`
(cards c85bf4e6 / d6f9384d lineage) and prior card evidence
(`data/bqes2/c85bf4e6-.../handoff-notes.md`):

| symbolId | name   | recorded lotSize | meaning |
|----------|--------|------------------|---------|
| 1        | EURUSD | omitted (0)      | NAME proven, lot UNPROVEN |
| 2        | GBPUSD | omitted (0)      | NAME proven, lot UNPROVEN |
| 4        | USDJPY | omitted (0)      | NAME proven, lot UNPROVEN |

The demo server's recorded `ProtoOASymbolByIdRes` shape omits `lotSize`.
No already-captured local payload proves a lotSize for ids 1/2/4.
**Therefore lotSize itself is NOT provable from local static evidence** —
the live-wire branch of AC1 is owner-gated (delegation hard rule: never
query the live broker; never touch /home/ava-agent/services/ayumi-engine,
systemd, broker, DuckDB, live ledgers).

## What the build does with that

1. `src/forex_bot/adapters/ctrader/lot_size_evidence.py` — typed
   `RecordedSymbolLot` table encoding exactly the facts above
   (`recorded_lot_size=0` = unproven, load-bearing) plus
   `validate_lot_interpretation(...)`, fail-closed:
   - config `symbol_id_map` naming a card-known id with a name that
     contradicts the recorded catalog → `LotSizeEvidenceError` at startup.
   - engine claiming a PROVEN contract size for an id whose recorded
     lot is unproven, with no config override → startup failure
     (a scale from nowhere is a guess).
   - engine proven size ≠ config override → startup failure.
   - owner-provided override with matching name → PROVEN status (the
     designed AC1 config path).
2. `src/forex_bot/ctrader_broker/service.py` `build_components` — calls
   the validator at composition time with the effective `symbol_id_map`.
3. Legacy `/100000` scale: **not present** in the volume path (rg
   verified: only a venue-derived pip-value comment in a test). Unproven
   ids keep `volume_lots=None` / UNKNOWN (cards d6f9384d, 882bb953).

## Owner-gated remainder

- **AC1 live-wire branch:** capture `ProtoOASymbolByIdReq/Res` for ids
  1/2/4 on a live demo session; if the server returns lotSize, either
  record a wire-capture fixture or populate config
  `symbol_id_map=1:EURUSD:<lot>,2:GBPUSD:<lot>,4:USDJPY:<lot>` from an
  owner-verified source. The validator will then report PROVEN and
  fail-closed on any future contradiction.
- **AC3:** deploy (Ava-only, Craig-gated) then check the journal:
  `grep 'symbol catalog: account=46877902'` and `49738376` — expect
  `lot_unproven=0` after the owner supplies proven lots (until then,
  UNKNOWN-volume semantics hold, which is the fail-closed intent).

## Tests

`tests/unit/adapters/ctrader/test_lot_size_evidence_a4e4d30c.py` — 8 tests,
run via `TEST_SCOPE_PY_PYTEST=<venv pytest> bash scripts/run_test_scope.sh <file>`
at committed HEAD (stdout in card handoff comment).
