# Promo Criteria — demo→live-ASK gate (card aeb6da8a)

Ratified by Owner 2026-11-02 (Option B, "Two fast weeks"). This gate earns
exactly one thing: Ava bringing Owner a "ready to consider live?" ask with an
evidence pack. Live trading happens only on Owner's explicit go, every time,
forever (standing rule 2026-11-02).

## Gate (per strategy, wave-5 demo engine)

ALL must hold over the window:

1. **Clean window:** 14 calendar days enabled with zero disabling judge events
   (R1/R2/R3/R5). R4 (quiet-regime flag) does not reset the clock — it is
   noted in the evidence pack. Any disable resets the window to re-enable date.
2. **Sample:** >=30 closed trades.
3. **Profitability:** net realized PnL > 0 after a 10% live-cost pad
   (slippage + commission allowance; tunable). Pack reports raw + padded.
4. **Worst dip:** max observed drawdown <= 5% of baseline ($10k).
5. **Account guard:** no R5 account-circuit trip inside the window.

## Mechanics

- Evaluated by the orchestrator (Ava) weekly at heartbeat or on demand —
  read-only over `data/demo_judge/state.json`,
  `logs/wave5_demo_paper/trades.jsonl`, `receipts.jsonl`, and
  `scripts/demo_judge.py` replay. No new engine code.
- Passing fires ONE ask per milestone. If Owner declines, the strategy keeps
  running on demo; re-ask only on materially new evidence (+30 further closed
  trades or a new equity high-water mark).
- The ask carries an allocation proposal sized against FTMO 1-Step bounds
  (3% daily / 10% total DD, $10k baseline); allocation is Owner's call.

## Verification (10-minute spot-check)

Read `data/demo_judge/state.json` for the candidate: `enabled`, `closed_trades`
>=30, `disabled_by` null; days since first_seen (`data/demo_judge/meta.json`)
>=14; replay `scripts/demo_judge.py` (read-only) and compare its per-strategy
table to the evidence pack — numbers must match; confirm `receipts.jsonl` has
no disabling receipts inside the window.

Full rationale + all candidate options (incl. rejected A/C):
/root/.openclaw/workspace/data/research/aeb6da8a-promo-criteria-draft.md

DELEG-REF: aeb6da8a-a4fb-4d6e-b847-d327cf08ad9d
