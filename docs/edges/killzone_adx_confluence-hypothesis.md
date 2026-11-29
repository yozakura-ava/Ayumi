# Hypothesis — Killzone + ADX confluence (wave 5, family kz-adx)

- Date: 2026-11-02. Author: Reina (wave-5 expansion, owner directive).
- Symbol/TF: XAUUSD, M15 + M5 (M5 admission-gated).
- Logic: killzone-bound N-bar range breakout (London/NY_AM/NY_PM only)
  AND'd with ADX-14 >= threshold. Confluence claim: session timing
  alone (killzone-mom wave-2/3 winners) leaves chop-zone fakeouts on
  the table; requiring trend STRENGTH (ADX floor) should raise PF per
  trade even at lower trade counts.
- Tuned axis: adx_threshold 20 / 23 / 26 (M15 full grid, M5 endpoints).
  Fixed: breakout_lookback=8, ADX period 14, geometry = 1.5xATR clamp
  (10-30 pips), TP 1R/2R/3R.
- Failure mode expected: trade count may fall below the go/no-go
  2-3 trades/window floor on M15; ADX lag may confirm after the
  breakout bar is gone.
- Gates: standard factory cost/spread + go/no-go, then FTMO 1-Step
  staging (PF>=1.15, Sharpe>0, majority windows, 3%/10% DD), then
  Optuna walk-forward (train-only, frozen 20% holdout).
