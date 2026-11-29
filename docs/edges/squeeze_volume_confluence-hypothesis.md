# Hypothesis — Squeeze + volume-flow confluence (wave 5, family sq-vol)

- Date: 2026-11-02. Author: Reina (wave-5 expansion).
- Symbol/TF: XAUUSD, M15 + M5 (M5 admission-gated).
- Logic: bandwidth-percentile squeeze (prior-bar bandwidth below its
  p-th percentile over trailing 100) arms a 20-bar range breakout;
  direction must ALSO carry MFI-14 flow (long: MFI >= floor; short:
  MFI <= 100-floor). 3-factor confluence: compression + expansion +
  volume flow. bb-squeeze (wave 2) had no flow filter.
- Tuned axis: mfi_floor 50 / 55 / 60 (M15 full, M5 endpoints).
  Fixed: bw_percentile 15, squeeze lookback 100, breakout 20, BB 20/2.0.
- Failure mode expected: XAUUSD exports with sparse volume fall back to
  range-weighted pseudo-volume (documented indicators.mfi fallback) —
  edge may be weaker than real-tick volume studies suggest.
