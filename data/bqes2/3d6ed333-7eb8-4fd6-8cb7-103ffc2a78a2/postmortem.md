# builder postmortem — card 3d6ed333 (stop-width probe rework)

Rin verdict: r1 APPROVE with zero MEDIUM+ and two LOW observations; review_rounds 1.
- Result: rework of scripts/rsi_v2/stop_width_probe.py — full window by default (no bar cap unless --max-bars; capped runs carry truncated true at top level and the report's first line says TRUNCATED RUN), every cell (families and baselines) costed through tournament.harness.cost_model_for(stageb.SYMBOL) with cost_modeled true per cell and the model named (None model refuses before any bar read), span per cell from the bars actually run (first bar, last bar, bars used, months_covered; trades_per_month = n_trades / months_covered), coverage guard (+60d start / -7d end) refusing short cells unless --allow-partial; gross and net stored per cell (expectancy_r_gross/expectancy_r, profit_factor_gross/profit_factor) with labelled report columns. First-build behavior preserved (stop rules a/b, IS-only guard, --allow-burnt-oos, loop_target sourcing).
- Why: the first full run was invalid — every cell capped at DEFAULT_MAX_BARS=8000, gross of costs, trades per month divided by full-window months. This build removes the root cause (default cap None) and pins the costing to the loop's own path.
- Artifact evidence (AC8 smoke, M15, kz-adx, rule a, full IS window, costed, 3m25s): bar_windows 2024-09-06T02:00Z to 2026-03-30T23:45Z, 36350 bars, 18.7566735 months, coverage_ok true; baseline long/short 36321 trades each (gross exp -0.036/-0.106, net -0.162/-0.232); kz-adx 1969 trades (gross -0.175, net -0.300); trades_per_month recomputed independently by Rin (36321/18.7566735 = 1936.4308 exact).
- Tests: tests/rsi_v2/test_stop_width_probe.py extended to 34 tests (capped run truncated in artifact+report, trades-per-month on a known-span fixture at 1e-9, coverage-guard refusal + --allow-partial, None-model refusal, gross+net fields, baseline-counts-consistent-with-span, H1 path end to end). Scoped runs: builder 34 passed; rin 34 passed in its own worktree; orchestrator 34 passed in the builder worktree; post-merge on main under cpu_guard 34 passed.
- Files: scripts/rsi_v2/stop_width_probe.py, tests/rsi_v2/test_stop_width_probe.py, this evidence dir, and the rin clearance pair under data/build-rin-reviews/. No other paths touched.
- LOW findings (no action required): hit_rate is recorded on the gross TP-hit definition (identical gross/net per cell; costs affect expectancy_r and profit_factor only, both stored gross+net per AC7); breakeven hit rate remains the geometry-implied gross rate, self-documented in breakeven_note.
- what would have caught this at checklist stage: an assertion on the written artifact of a default real run — full window span (first bar within 60 days of window start) and cost_modeled true on every cell — would have failed the first build's smoke before review; this rework's checklist carries that artifact-number class of edge case and the review checked the artifact, not the code's intent.

---BUILD-METADATA---
card_id: 3d6ed333-7eb8-4fd6-8cb7-103ffc2a78a2
build_id: 3d6ed333-stop-width-probe-rework-20261216
builder: "tsubaki"
build_date: "2026-12-16"
skills_used: [pre-build-checklist, builder-review-handoff]
tools_used: [exec, write, edit]
models_used: [zai/glm-5.3-flash]
review_rounds: 1
issues_found: {r1: {critical: 0, high: 0, medium: 0, low: 2}}
total_issues: 2
test_status: pass
time_started: "2026-12-16T07:12:23Z"
time_completed: "2026-12-16T07:56:49Z"
integration_points_touched: 1
base_commit: 6c891303
build_commit: 852a91ae
merge_commit: 98adc68cbebc540c8eda5b6d52b464be4bb01703
verified_by: "rin (iter 1/4 APPROVE)"
---END-BUILD-METADATA---

DELEG-REF: aa416d80-8099-4037-a474-2e81f605f895
