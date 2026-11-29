# Hopper Scorer Calibration — Human Ranking (2026-11-01)

Author: Satsuki (research subagent, depth 1). Read-only on code; new file only.
Scope: the 10 hand-written briefs in `docs/edges/`, judged on edge-hypothesis clarity,
testability, evidence quality, regime realism, FTMO 1-Step Standard risk fit
(3% daily / 10% total DD), and kill-date discipline. Machine ranking produced by
`scripts/hopper_calibrate.py` (branch `reina/a8c17d33-hopper-wave1`, commit 71225963).

## Human ranking (best → worst)

1. **ttc_xauusd** — Strongest brief in the set. Only strategy with walk-forward evidence
   above breakeven (M15 PF=2.25 2/5 windows, M5 PF=1.46 2/5, 31/61 trades). Mechanism is
   well-argued (confluence cascade, HTF alignment, killzones, LBMA fixings). Evidence
   spans ICT/microstructure literature plus academic anchors (Lyons 2001, Hendershott et
   al. 2011). Regime realism excellent — names DXY-correlation breaks, COMEX rolls,
   thin-session gaps. Kill criteria are observable and specific (including the window-4
   all-winner anomaly as a bug detector). Risk fit: honest about 3/5 windows failing and
   the PF-cap concern; status PROMISING/VERIFY, not ship. Main weakness: Optuna over-fit
   risk on 14 tuned parameters, correctly self-flagged.
2. **killzone_momentum** — Structurally sound hypothesis with the best academic grounding
   in the set (Andersen & Bollerslev 1997, Osler 2003, BIS Triennial). Failure modes are
   concrete and observable (range-expansion trigger, event-in-killzone, DST). Honest
   MARGINAL verdict: 0/7 cells passed, and it says so. Kill criteria specific. Risks:
   ADX≥15 too permissive, sample sizes <50 trades, hard-coded UTC/DST gap — all
   self-identified.
3. **london_breakout_retest** — Most intellectually honest KILL in the set: calls its own
   headline PF=4.00 cell "a 6-trade sample — statistically meaningless." Evidence section
   rich (Andersen & Bollerslev, Osler, BIS). Failure modes include deployment hazards
   (news gate absent, cooldown starvation, range filter excluding most gold days). Kill
   criteria observable. Ranked above SRMR+ because evidence quality and self-critique are
   stronger even though both end in KILL.
4. **srmr_plus** — Regime-aware mechanism is the best-designed reversion idea in the set
   (ADX<20 gate + RSI counter-side confirmation is a genuinely thoughtful construction).
   Honest DEFER verdict with PF=0.36 across 12 cells admitted. Weaknesses: evidence is
   thinner (Park & Irwin secondary, Harris 1986 loose), six tuned parameters flagged as
   over-fit, and the XAUUSD pip-size bug silently corrupts part of its own test grid.
   Kill criteria good; DD trigger (5%) conservative and FTMO-compatible.
5. **killzone_momentum_tuned** — Honest about its own danger ("over-relaxing parameters
   may increase false signals; if results are worse than defaults, the edge doesn't
   exist") and gives falsifiable performance targets. But: no evidence section, no
   alternative-explanations section, no kill criteria section, and every tuning move
   (range 8→4, ADX 15→12, breakout mult 0.3→0.2) loosens gates with zero data behind it.
   Poor risk fit as written — loosened gates with no evidence is exactly how a 3% daily
   DD gets breached.
6. **momentum_m15** — Same thin schema as the tuned variant; no evidence, no alternative
   explanations, no kill criteria, no mechanism depth (five bullets). Has FTMO-aware
   targets (0.5% risk, ≤8% DD) which is a point in its favor. But claims ("oldest
   validated edges in FX") are asserted, not cited. Not kill-worthy on honesty grounds,
   just far below the top tier on every dimension.
7. **donchian_atr_trend** — Thorough, honest brief (mean PF=0.09 across 12 cells,
   "worse than random," STOP IMMEDIATELY), good failure modes and kill criteria.
   Ranked below the thin briefs' tier boundary only because the strategy is dead on the
   evidence and the brief is analysis of a corpse; as a *document* it is actually better
   than 5 and 6 — the split below reflects strategy viability, not prose quality.
8. **bb_rsi_reversion** — Deprecated by its own author; PF<0.3 across 12 cells; three
   documented structural code bugs (inverted confidence formula, 1:1 R:R, vol filter
   excluding the working regime). Excellent forensic documentation, but zero viability
   and explicit do-not-register recommendation.
9. **volatility_regime_breakout** — Zero trades across 9 cells; named logical
   contradiction (signals on the pre-breakout bar). Kill criteria already triggered.
   Slightly above squeeze only because the brief sketches a viable refactor path
   (§A.3) for the underlying hypothesis.
10. **volatility_squeeze** — Zero trades across 9 cells; the most blatant self-
    contradiction (ADX≥20 required during a squeeze, where ADX is by definition low).
    Correctly recommends deprecation and defers to dual_tf_squeeze_pro.

## Good / bad split

- **Good (4):** ttc_xauusd, killzone_momentum, london_breakout_retest, srmr_plus
  — sound or honestly-evaluated hypotheses, real evidence sections, observable kill
  criteria. (Note: "good" = brief quality + viable hypothesis path, NOT deploy-ready;
  only ttc_xauusd has above-breakeven walk-forward evidence.)
- **Bad (6):** killzone_momentum_tuned, momentum_m15, donchian_atr_trend,
  bb_rsi_reversion, volatility_regime_breakout, volatility_squeeze
  — either evidence-free thin briefs, dead strategies, or self-contradictory logic.

## Machine calibration output (scripts/hopper_calibrate.py)

Human order supplied:
`ttc_xauusd,killzone_momentum,london_breakout_retest,srmr_plus,killzone_momentum_tuned,momentum_m15,donchian_atr_trend,bb_rsi_reversion,volatility_regime_breakout,volatility_squeeze`
Good: first 4 above; Bad: last 6.

```json
{
  "generated_at": "2026-11-01T23:12:28+00:00",
  "machine_ranking": [
    "london_breakout_retest",
    "volatility_regime_breakout",
    "killzone_momentum",
    "donchian_atr_trend",
    "volatility_squeeze",
    "ttc_xauusd",
    "bb_rsi_reversion",
    "srmr_plus",
    "momentum_m15",
    "killzone_momentum_tuned"
  ],
  "human_ranking": [
    "ttc_xauusd",
    "killzone_momentum",
    "london_breakout_retest",
    "srmr_plus",
    "killzone_momentum_tuned",
    "momentum_m15",
    "donchian_atr_trend",
    "bb_rsi_reversion",
    "volatility_regime_breakout",
    "volatility_squeeze"
  ],
  "rank_agreement": 0.4889,
  "gate_threshold": 0.8,
  "gate_pass_rank": false,
  "good_bad_inversion": false,
  "scores": {
    "london_breakout_retest": 0.4675,
    "volatility_regime_breakout": 0.4675,
    "killzone_momentum": 0.4525,
    "donchian_atr_trend": 0.415,
    "volatility_squeeze": 0.415,
    "ttc_xauusd": 0.3625,
    "bb_rsi_reversion": 0.3325,
    "srmr_plus": 0.3325,
    "momentum_m15": 0.33,
    "killzone_momentum_tuned": 0.3
  }
}
```

## Verdict

- Rank agreement: **0.4889** (gate threshold 0.80 — FAIL)
- Good/bad inversion: **False** (no good brief ranked below a bad brief by the machine, but only because the machine's scores fail to separate the tiers at all — see below)
- Auto-promote gate recommendation: **DO NOT OPEN.** Three reasons:
  1. Rank agreement 0.4889 is far below the 0.80 W1→W2 gate threshold — the scorer's
     ordering disagrees materially with a careful human reading.
  2. The scorer's top pick by raw quality is driven by section/citation keyword density,
     not substance: `volatility_regime_breakout` (a zero-trade, self-contradictory kill)
     ranks #2 machine-wide at 0.4675 — tied with `london_breakout_retest` — because its
     evidence section is citation-dense, while `ttc_xauusd` (the only brief with real
     above-breakeven walk-forward evidence) scores 0.3625 and lands #6. The scorer
     rewards prose shape, not evidence *quality*; the dimensions are not yet measuring
     what the rubric intends.
  3. All 10 scores land in the 0.30–0.47 band — human_gate/rescore territory anyway —
     and the scorer correctly promoted nothing in calibration mode.
  The scorer needs recalibration (e.g. evidence-quality weighting tied to walk-forward
  results rather than citation counts, and a penalty for zero-trade/contradiction
  verdicts) before rank agreement can be re-measured. Recommendation only — Ava/owner
  decide whether to open the gate.
