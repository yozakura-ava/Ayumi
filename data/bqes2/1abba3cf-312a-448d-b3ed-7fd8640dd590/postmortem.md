# builder postmortem — card 1abba3cf (stop-width probe)

Rin verdicts: r1 REWORK with 1 MEDIUM and 1 LOW; r2 APPROVE with zero MEDIUM+ findings, review_rounds 2.
- Result: probe driver scripts/rsi_v2/stop_width_probe.py (new) + tests/rsi_v2/test_stop_width_probe.py (new). 4 families + long/short every-bar baseline cells, stop rule (a) emitted clamp / (b) 1x ATR14 uncapped (recovered, see AC8), target 1.5R strictly via stageb.apply_loop_target, IS-only guard (refuses holdout before any bar read; --allow-burnt-oos labels burnt), JSON schema stop-width-probe-v1 with geometry, per-cell metrics (n_trades, hit rate, break-even hit rate, expectancy_r, profit_factor, time-stop share, trades/month), bar_windows bounds, family-minus-baseline deltas per stop rule and timeframe, per-cell verdict lines; --report markdown with one row per cell + delta columns.
- AC8 answer: raw ATR14 IS recoverable. Strategies emit only sl_pips = clamp(1.5*ATR14,10,30) pips, but state.atr (MarketState, forex_bot/backtest/types.py) is a pure function of the trailing 15 bars — exactly what _signal consumed. atr14_at() replicates it (incl. the 0.0001 sub-15-bar branch); pinned equal to MarketState.atr by test.
- AC1 math: constant-TR=4 synthetic fixture (30 flat + 30 rising-2/bar + 31 falling-2/bar) with hand-computed long (62 trades, hit 29/62, E=(43.5-32)/62, PF=43.5/32) and short (62 trades, hit 31/62, E=15.5/62, PF=45.5/30) cells incl. eod force-close trades, matched to 1e-9. Time-stop fixture: 43/172 max_hold hand-counted.
- AC2: below-floor (ATR 0.04 = 0.4 pips) and above-cap (ATR 10 = 100 pips) fixtures prove both clamp ends absent; family rewrite and baseline builder produce identical distances.
- Iterations: 5 scoped runs to green — fixes: module path (scripts/rsi_v2), falling-stretch off-by-one, atr14_at window off-by-one (15 TRs vs MarketState's 14), baseline first entry bar 30→29 (walk convention), walk_signals strategy_id must be the family key (stageb baseline convention "fam", not the "-v5" cache id), artifact bar_windows added for AC4.
- AC7 smoke: 4.1s wall, artifact data/rsi/spot-checks/stop-width-probe-smoke-1abba3cf.json (valid schema, bar_windows inside IS), report markdown written. Exact command in ac8-smoke-command.txt (repo-relative, runnable from any clean checkout with the engine venv; numpy dependency rules out the system python).
- Files: scripts/rsi_v2/stop_width_probe.py, tests/rsi_v2/test_stop_width_probe.py, this evidence dir. No other paths touched; stageb.py and emission.py byte-untouched.

---BUILD-METADATA---
card_id: 1abba3cf-312a-448d-b3ed-7fd8640dd590
build_id: 1abba3cf-stop-width-probe-20261216
builder: "tsubaki"
build_date: "2026-12-16"
skills_used: [builder-review-handoff, evidence-at-committed-head]
tools_used: [exec, write, edit]
models_used: [zai/glm-5.3-flash]
review_rounds: 2
issues_found: {r1: {critical: 0, high: 0, medium: 1, low: 1}, r2: {critical: 0, high: 0, medium: 0, low: 0}}
total_issues: 2
test_status: pass
time_started: "2026-12-16T06:36:47Z"
time_completed: "2026-12-16T07:10:23Z"
integration_points_touched: 1
base_commit: 7e87269b
build_commit: 73c23282
merge_commit: 036844fe8842dbb62451dcf28a75e97d680fbcee
verified_by: "rin (iter 2/4 APPROVE, verdict relayed, sessions rin:2cee8eb9 + rin:c1057dde)"
allowed_files: [scripts/rsi_v2/stop_width_probe.py, tests/rsi_v2/test_stop_width_probe.py, data/bqes2/1abba3cf-312a-448d-b3ed-7fd8640dd590/**, data/rsi/spot-checks/**]
---END-METADATA---

What would have caught this at checklist stage: the pre-build checklist recorded the stageb NET cost convention but asked no edge case requiring an explicit cost-convention disclosure in both the cell_metrics docstring and the artifact geometry; a checklist line mandating a cost-model assertion in the output-schema test would have caught the r1 MEDIUM before review.
