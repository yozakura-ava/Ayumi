# Ayumi Strategy Registry — v1

**Date:** 2026-10-25 · **Part of:** Phase-3 C3 (REQ ate-9).
One entry per hypothesis doc in `docs/edges/*-hypothesis.md` (10 docs, immutable sources).
Lifecycle states: `docs/research/strategy-lifecycle.md`. Rejections: `docs/research/rejected-index.md`.
Event source: `data/research/experiment_ledger.jsonl` (C1 wrapper, merged 2026-10-25, commit eec860d0; 7 runs recorded 2026-10-25 — this layer is new, most historical evidence predates the ledger and is cited directly).
Every claim cites its artifact path (evidence-verified-profile pattern). Profile pattern origin: `docs/research/strategy-profiles/`.

---

## 1. bb_rsi_reversion

- **Hypothesis doc:** `docs/edges/bb_rsi_reversion-hypothesis.md` (immutable)
- **Lifecycle state:** `rejected` — deprecated by its own author; PF < 0.3 in all 12 SRF cells
- **Key assumptions:** BB(20,2σ) extremes mark over-extension; RSI(14) confirms exhaustion; reversion to band middle
- **Known weaknesses (documented):** confidence formula inverse to mean-reversion logic; TP at BB middle too tight (hypothesis doc §Flaws 1–3); source module docstring deprecates strategy
- **Evidence:** `docs/edges/bb_rsi_reversion-hypothesis.md`; SRF sweep `docs/research/strategy-profiles/srf_m15_sweep_2026-07-22.md`
- **Ledger:** no runs yet (predates wrapper)

## 2. donchian_atr_trend

- **Hypothesis doc:** `docs/edges/donchian_atr_trend-hypothesis.md` (immutable)
- **Lifecycle state:** `rejected` — mean PF 0.09 across 12 SRF cells; blend contribution deeply negative
- **Key assumptions:** Donchian breakout persistence + EMA(50) filter + ATR trailing stop (trail is the primary exit); ADX≥20 as regime gate
- **Known weaknesses:** ADX≥20 alone insufficient as regime gate; whipsaw post-news; HTF trend exhaustion (>8 ATR from H4 EMA50)
- **Evidence:** `docs/research/strategy-profiles/srf_m15_sweep_2026-07-22.md`; blend eval (donchian_atr_trend_v2 M15: 2006 trades, PF 0.72, −$16,022) `docs/research/strategy-profiles/blend_evaluation_raw_2026-07-22.md`; gate-loosening variants all ≤PF 1.03 `docs/research/strategy-profiles/gate_loosening_study_2026-07-22.md`
- **Ledger:** no runs yet

## 3. killzone_momentum

- **Hypothesis doc:** `docs/edges/killzone_momentum-hypothesis.md` (immutable)
- **Lifecycle state:** `walk_forward` (under re-evaluation) — DSR walk-forward 2026-08-01 killed it (edge prob < 50%), but the 2026-09-08 harness re-run found KZ was a dead leg (0 signals due to missing `h4_bars` bug); post-fix run shows 187 signals, verdict pending
- **Key assumptions:** session-range sweep → killzone retest captures institutional re-pricing; rejection-candle + ADX≥15 + EMA(50) filters
- **Known weaknesses:** range-expansion days break the pattern (session_range > 1.5× 20-day median); PF 0.78–0.94 in most harness variants
- **Evidence:** `docs/research/strategy-profiles/gate_loosening_study_2026-07-22.md` (baseline PF 0.943; best adx_[15,30] PF 1.178, not sustained); `reports/blend-walkforward-2026-08-01/dsr_report.md` (Kill); `reports/blend-harness-2026-09-08-rerun4/README.md` (KZ revived: 187 signals, 0 errors)
- **Ledger:** no runs yet

## 4. killzone_momentum_tuned

- **Hypothesis doc:** `docs/edges/killzone_momentum_tuned-hypothesis.md` (immutable)
- **Lifecycle state:** `spec` — parameters defined (range 8→4 pips, ADX 15→12, retest tolerance 1.0→1.5 ATR); no verified result artifact found on 2026-10-25 sweep of `docs/research/` + `reports/`
- **Key assumptions:** gold-tuned defaults are too restrictive for FX pairs; relaxation raises entry count without destroying the edge
- **Known weaknesses:** self-declared risk — over-relaxation may increase false signals; targets WR≥40%, PF≥1.2, ≥15 trades/window
- **Evidence:** hypothesis doc only (targets unmet/untested on disk)
- **Ledger:** no runs yet

## 5. london_breakout_retest (LBO)

- **Hypothesis doc:** `docs/edges/london_breakout_retest-hypothesis.md` (immutable)
- **Lifecycle state:** `paper` — validated in the Jul-22 sprint and wired into the forward-test blend as 5th strategy
- **Key assumptions:** Asian range → London sweep → retest-within-4h captures institutional rebalancing; range filter 8–60 pips
- **Known weaknesses:** news-driven breakouts that never retest; thin Asian sessions produce phantom levels; only ~7.3 trades/year (frequency gap)
- **Evidence:** PF 3.98 zero-cost / **PF 2.07 under FTMO realistic costs, 80% WR** — `docs/research/strategy-profiles/consolidated_findings_2026-07-22.md`; WF detail `docs/research/strategy-profiles/lbo_walk_forward_2026-07-22.md`; profile `docs/research/strategy-profiles/london_breakout_retest_2026-07-22.md`
- **Ledger:** no runs yet

## 6. momentum_m15

- **Hypothesis doc:** `docs/edges/momentum_m15-hypothesis.md` (immutable)
- **Lifecycle state:** `hypothesis` — targets defined (WR≥45%, PF≥1.3, DD≤8%); no implementation result artifact found on 2026-10-25
- **Key assumptions:** N-bar range breakout + EMA50 + ADX≥20 on EURUSD/GBPUSD M15 captures session momentum
- **Known weaknesses:** whipsaw in low-ADX; EMA50 lag; tight EURUSD M15 ranges
- **Evidence:** hypothesis doc only
- **Ledger:** no runs yet

## 7. srmr_plus

- **Hypothesis doc:** `docs/edges/srmr_plus-hypothesis.md` (immutable)
- **Lifecycle state:** `paper` (live-paused for calibration since 2026-10-24) — historically the strongest baseline (PF 1.29, +$333, WR 67.6%) but live signal-drought and regime-gate sensitivity triggered a Owner-approved pause-and-recalibrate
- **Key assumptions:** regime-gated (ADX<20) mean reversion of session-range extremes with wrong-side RSI confirmation; 1R–1.5R window
- **Known weaknesses:** central-bank event days turn first-touch into continuation; ADX rising intraday inverts the edge; XAUUSD signal drought with FX-calibrated defaults
- **Evidence:** `docs/research/strategy-profiles/gate_loosening_study_2026-07-22.md` (baseline PF 1.29); drought diagnosis `docs/research/briefs/srmr-plus-signal-drought-xauusd-2026-08-12.md`; calibration verdict `data/research/srmr_calibration_2026-10-24.md`; hour-filter analysis `docs/research/srmr-hour-filter-analysis.md`
- **Ledger:** no runs yet

## 8. ttc_xauusd

- **Hypothesis doc:** `docs/edges/ttc_xauusd-hypothesis.md` (immutable)
- **Lifecycle state:** `rejected` — fresh re-verification found the PF=8.02/WR=86.3% claim was a mis-attribution of an SRMR+ result file; actual full-data re-run: mean PF 0.797, WR 41.4%, 0/5 windows; DSR walk-forward independently killed it
- **Key assumptions:** 14+-confluence weighted scoring on XAUUSD M15; Optuna per-symbol overrides (mw_base_confidence 0.45, min_confidence 0.50, rsi_divergence_boost 0.2)
- **Known weaknesses:** Optuna overfit to short swings (lookback 5→10 raises mean PF 0.797→1.324); DXY-gold correlation breaks during policy pivots
- **Evidence:** verification report `docs/research/strategy-profiles/ttc_xauusd_verification_2026-07-22.md`; DSR kill `reports/blend-walkforward-2026-08-01/dsr_report.md`; mis-attributed claim source `docs/research/strategy-optimization-research.md` §A.1
- **Ledger:** no runs yet

## 9. volatility_regime_breakout (VRB)

- **Hypothesis doc:** `docs/edges/volatility_regime_breakout-hypothesis.md` (immutable)
- **Lifecycle state:** `rejected` — logic bug: signals on the pre-breakout "before" bar; zero trades across all 9 SRF cells (1 trade total in blend eval, a loss)
- **Key assumptions:** low-vol regime precedes directional vol expansion (volatility clustering, Cont 2001)
- **Known weaknesses:** conditions mutually contradictory (low ATR + mid-range + clear trend ≈ impossible); name/implementation mismatch
- **Evidence:** `docs/edges/volatility_regime_breakout-hypothesis.md`; `docs/research/strategy-profiles/srf_m15_sweep_2026-07-22.md`; `docs/research/strategy-profiles/blend_evaluation_raw_2026-07-22.md` (1 trade, −$50)
- **Ledger:** no runs yet

## 10. volatility_squeeze

- **Hypothesis doc:** `docs/edges/volatility_squeeze-hypothesis.md` (immutable)
- **Lifecycle state:** `rejected` — logic bug: requires ADX≥20 during the squeeze, but squeeze structurally implies ADX<20; zero trades across all 9 SRF cells. Dual_tf_squeeze_pro variant trades (1427 M15 trades, PF 0.85 in blend eval) but remains unprofitable
- **Key assumptions:** TTM squeeze (BB inside KC) → expansion breakout on release
- **Known weaknesses:** ADX gate contradiction; all squeeze-variant blend results negative
- **Evidence:** `docs/edges/volatility_squeeze-hypothesis.md`; `docs/research/strategy-profiles/srf_m15_sweep_2026-07-22.md`; `docs/research/strategy-profiles/blend_evaluation_raw_2026-07-22.md`; gate-loosening squeeze variants `docs/research/strategy-profiles/gate_loosening_study_2026-07-22.md`
- **Ledger:** no runs yet

---

## State distribution (2026-10-25)

| State | Count | Strategies |
|---|---:|---|
| hypothesis | 1 | momentum_m15 |
| spec | 1 | killzone_momentum_tuned |
| walk_forward | 1 | killzone_momentum |
| paper | 2 | london_breakout_retest, srmr_plus |
| rejected | 5 | bb_rsi_reversion, donchian_atr_trend, ttc_xauusd, volatility_regime_breakout, volatility_squeeze |
| qualified | 0 | — |

## Related non-hypothesis-doc research (index only, see rejected-index.md)

Contingency strategies from AYUAA-534 (`reports/contingency_strategies_if_sweeps_fail.md`) — VAPS, and 4 adaptive approaches — remain **unscheduled ideas**, not registry entries until they get hypothesis docs.
