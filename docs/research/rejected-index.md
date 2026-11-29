# Rejected-Idea Index (the graveyard)

**Date:** 2026-10-25 · **Part of:** Phase-3 C3 (REQ ate-9).
Purpose: before researching/tuning anything, search this file first. Every entry = an idea tried and rejected, with the why and the evidence. Do not re-run a rejected approach without addressing the recorded reason in a new hypothesis-doc revision.

Search hints: `rg -i "<term>" docs/research/rejected-index.md`

---

### R-001 BB + RSI mean reversion (bb_rsi_reversion)
- **Hypothesis:** close beyond 2σ BB + RSI confirmation reverts to band middle.
- **Why rejected:** PF < 0.3 in all 12 SRF cells; implementation has 3 documented logic flaws (confidence formula inverted, TP too tight); deprecated by author in source docstring.
- **Evidence:** `docs/edges/bb_rsi_reversion-hypothesis.md`; `docs/research/strategy-profiles/srf_m15_sweep_2026-07-22.md`
- **Date:** 2026-07-22 (SRF sweep); doc deprecation earlier.

### R-002 Volatility Regime Breakout (VRB) as implemented
- **Hypothesis:** low-vol regime → high-vol directional expansion breakout.
- **Why rejected:** zero trades in all 9 SRF cells — implementation signals on the pre-breakout bar (name/logic contradiction), not a tuning problem.
- **Evidence:** `docs/edges/volatility_regime_breakout-hypothesis.md`; `docs/research/strategy-profiles/srf_m15_sweep_2026-07-22.md`
- **Date:** 2026-07-22.

### R-003 Volatility squeeze with ADX≥20 gate (incl. during-squeeze gating)
- **Hypothesis:** TTM squeeze (BB inside KC) release → explosive breakout.
- **Why rejected:** requiring ADX≥20 during a squeeze is self-contradictory (squeeze ≡ ADX<20); zero trades across 9 cells. Relaxed dual_tf_squeeze_pro variant still unprofitable (PF 0.85, 1427 M15 trades); gate-loosening variants max PF 1.667 on 14–31 trades (not viable trade count).
- **Evidence:** `docs/edges/volatility_squeeze-hypothesis.md`; `docs/research/strategy-profiles/blend_evaluation_raw_2026-07-22.md`; `docs/research/strategy-profiles/gate_loosening_study_2026-07-22.md`
- **Date:** 2026-07-22/23.

### R-004 Donchian ATR trend at SRF params
- **Hypothesis:** Donchian breakout + EMA(50) + ATR trail; ADX≥20 regime gate suffices.
- **Why rejected:** mean PF 0.09 across 12 SRF cells; blend contribution −$16,022 over 2006 M15 trades; every gate-loosening variant PF ≤ 1.03 with rising DD (adx_none: PF 0.955, DD 15.8%).
- **Evidence:** `docs/research/strategy-profiles/srf_m15_sweep_2026-07-22.md`; `docs/research/strategy-profiles/blend_evaluation_raw_2026-07-22.md`; `docs/research/strategy-profiles/gate_loosening_study_2026-07-22.md`
- **Date:** 2026-07-22/23.

### R-005 "No viable gate loosening" finding (SRMR+/killzone) — SUPERSEDED
- **Hypothesis:** regime gates could not be loosened without destroying blend edge.
- **Why rejected-as-stated:** the finding was an artifact of incomplete regime data; the corrected re-run inverted it (SRMR+ profitable at baseline, PF 1.29). Kept as a caution: conclusions from incomplete regime-detection warmup are unreliable. The current finding is "loosening mostly doesn't help" (see R-004 evidence), not "no viable loosening exists."
- **Evidence:** `docs/research/strategy-profiles/consolidated_findings_2026-07-22.md` (§ inverted study); `docs/research/strategy-profiles/gate_loosening_study_2026-07-22.md`
- **Date:** 2026-07-22 (superseded same day).

### R-006 TTC XAUUSD PF=8.02 / WR=86.3% claim
- **Hypothesis:** Optuna-tuned TTC confluence stack on XAUUSD M15 clears PF≥1.3 with 2/5 WF windows.
- **Why rejected:** the spectacular number was a **mis-attribution** — the source JSON was an SRMR+ run, not TTC. Fresh full-data re-run: mean PF 0.797, WR 41.4%, 0/5 windows; DSR walk-forward killed all 6 blend candidates (edge prob < 50%). Optuna tuning shown overfit (lookback 5→10 lifts mean PF to 1.324).
- **Evidence:** `docs/research/strategy-profiles/ttc_xauusd_verification_2026-07-22.md`; `reports/blend-walkforward-2026-08-01/dsr_report.md`; claim origin `docs/research/strategy-optimization-research.md` §A.1
- **Date:** 2026-07-22 verification; 2026-08-01 DSR.

### R-007 Indicator-based fixed-parameter strategies surviving regime changes (AYUAA-534 context)
- **Hypothesis:** parameter sweeps can make the 4-strategy indicator cohort (Supertrend RSI, Keltner, Momentum ×2) viable.
- **Why rejected:** historical pass rate 18% (2/11); the 8 NO-GO pattern showed window-0 passes → windows 3–4 fail catastrophically. Verdict: architecture problem (fixed params don't survive regime change), not a parameter problem.
- **Evidence:** `reports/contingency_strategies_if_sweeps_fail.md` (Executive Summary)
- **Date:** AYUAA-534 research period (file undated; pre-2026-07-24).

### R-008 SRMR+ with FX-default config on XAUUSD M15 (live)
- **Hypothesis:** FX-calibrated SRMR+ defaults can run live on XAUUSD.
- **Why rejected-for-live:** 62 evaluations / 0 signals in 15 hours — defaults far too restrictive for gold; validated XAUUSD M15 params (`srmr_xauusd_m15` in strategies.yaml) are required. (This is a config rejection, not a strategy rejection — SRMR+ itself remains in `paper`.)
- **Evidence:** `docs/research/briefs/srmr-plus-signal-drought-xauusd-2026-08-12.md`
- **Date:** 2026-08-12.
