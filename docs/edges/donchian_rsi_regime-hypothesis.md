# Hypothesis — Donchian + RSI regime confluence (wave 5, family dc-rsi)

- Date: 2026-11-02. Author: Reina (wave-5 expansion).
- Symbol/TF: XAUUSD, M15 + M5 (M5 admission-gated).
- Logic: Donchian channel breakout (prior N-bar high/low) gated by an
  RSI-14 regime floor (long: RSI >= 52 and <= 80; short mirrored).
  Confluence claim: wave-3 donchian-bo failed flat (negative Sharpe,
  PF<1, 0/13 go-no-go) WITHOUT a regime filter — the channel break
  alone bought exhausted moves. The RSI floor is the minimal missing
  confirmation; keeping the channel trigger makes it a clean A/B
  against the wave-3 negative result.
- Tuned axis: donchian_period 20 / 26 / 32 (M15 full, M5 endpoints).
  Fixed: RSI period 14, regime floor 52, geometry as above.
- Failure mode expected: still negative if gold's M15 channel breaks
  are mean-reverting regardless of regime; long-only-biased drift.
