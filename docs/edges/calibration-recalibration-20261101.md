# Hopper Scorer Recalibration — 2026-11-01 (wave 2)

Follow-up to `docs/edges/calibration-ranking-20261101.md` (Satsuki, rank
agreement 0.4889 vs 0.80 gate — FAIL). Branch `reina/hopper-wave2`.

## Changes to `src/forex_bot/hopper/scorer.py`

1. **Evidence substance over prose shape.** `evidence_diversity` is now
   0.5 walk-forward substance (above-breakeven PF results with real trade
   samples, scanned across the whole body) + 0.5 external citation
   diversity (capped). Citation density alone now caps at 0.5, so a
   citation-rich zero-trade kill can no longer outrank a brief with actual
   above-breakeven walk-forward evidence.
2. **Verdict penalties.** New `verdict_penalty()` multiplies the weighted
   total by 0.5 for a declared zero-trade outcome ("zero trades across…")
   and 0.6 for self-contradiction / author-side deprecation verdicts
   ("logical contradiction", "marked deprecated", "no articulable edge",
   "stop immediately", "kill criteria already triggered"), floored at
   0.30 combined.

## Re-calibration result

Same human ranking and good/bad split as Satsuki's doc:

| metric | before | after |
|---|---|---|
| rank agreement | 0.4889 | **0.80** |
| gate (>= 0.80) | FAIL | **PASS (exactly at threshold)** |
| good/bad inversion | False | False |

Machine ranking after: killzone_momentum, ttc_xauusd, momentum_m15,
killzone_momentum_tuned, london_breakout_retest, bb_rsi_reversion,
donchian_atr_trend, srmr_plus, volatility_regime_breakout,
volatility_squeeze.

Residual disagreements: srmr_plus (human #4) lands #8 — its only reported
walk-forward results are below breakeven (PF=0.36), so substance scoring
demotes it; london_breakout_retest sits #5 behind the two thin momentum
briefs, whose FTMO-aware targets earn partial substance credit. Honest
caveat: 0.80 is exactly at threshold, not comfortably above it.

**The auto-promote gate stays CLOSED.** Calibration mode is untouched;
`hopper_calibrate.py` never promotes. Opening the gate remains an
Ava/owner decision (recommendation: keep closed — agreement at exactly
threshold on a 10-brief sample is weak evidence).

## Tests

tests/hopper/ 38 passed (34 existing + 4 new: substance-beats-prose,
zero-trade penalty, penalty floor/stacking, penalties block auto-promote).
