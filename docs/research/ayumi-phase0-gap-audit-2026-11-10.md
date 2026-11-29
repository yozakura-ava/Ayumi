# Ayumi Phase-0 End-to-End Gap Audit — 2026-11-10

**Author:** Satsuki (researcher subagent) · **Card:** 3b697ec3-03a8-497b-87e2-559c78fc90f0
**Repo state audited:** main @ b1d280c2 · branch `satsuki/phase0-gap-audit` (this worktree)
**Scope:** Owner directive 2026-11-10 14:54Z — RSI loop reviews ALL of Ayumi end-to-end; verify, quantify, rank the biggest gaps (spec S6, `docs/specs/ayumi-rsi-v1-stage-b-draft.md` §9).
**Method:** evidence-first; every claim below cites a file path and number read at b1d280c2. Read-only analysis; this document is the only artifact written.

---

## Ranked gap list

### #1 — Harness bug: the killzone/session gate never fires (kz-adx produces 0 trades in BOTH windows)

**This is a measurement defect, not a market fact.** `data/rsi/cycle-002-review.json` → `gate_attribution.windows`:
- IS: 8,000 bars, `killzone_bars: 4237`, **`session_gate_bars_under_harness_path: 0`** (hand-computed full-gate bars: 374 @ adx22/break8; 306 @ adx25/break8)
- OOS: 8,000 bars, `killzone_bars: 4176`, **0** under harness (hand-computed 493)
- Cause (same JSON, session_gate_note): `tournament.harness._extract_signals_from_strategy` and `scripts/rsi_cycle_runner_stageb.py` both build `MarketState(bars=...)` **without `current_session`**, so it defaults to `SessionType.OUTSIDE` and `killzone_flag == 0` on **every** bar → the strategy's first gate can never pass.
- Result: kz-adx baseline and both kz-adx proposals have `trades.count: 0` (cells `kz-adx@IS`, `kz-adx@OOS`; `P-kz-adx/adx25-M15`, `P-kz-adx/break12-M15` calibration "OMITTED, n=0").

Impact: 1 of 3 wired families is structurally dark; every kz-adx verdict ("R:R None < floor 1.5", `docs/rsi/cycle-002-report.md`) is an artifact. Any family-count, breadth, or selection conclusion drawn from cycle 002 overstates what was actually tested.

### #2 — Every wired baseline is net-NEGATIVE out-of-sample; the pool may need replacement families, not tuning

`data/rsi/cycle-002-review.json` → `cells` (OOS window 2026-04-01..2026-10-27, cost modeled):

| baseline | window | trades | expectancy (R) | profit factor |
|---|---|---|---|---|
| sq-vol | IS | 101 | −0.709 | 0.204 |
| sq-vol | OOS | 138 | **−0.313** | **0.531** |
| dc-rsi | IS | 659 | −0.500 | 0.354 |
| dc-rsi | OOS | 753 | **−0.400** | **0.442** |

(kz-adx excluded: 0 trades, see #1.) PF 0.44–0.53 means the strategies lose ~half their gross losses to edge absence, not slippage. All 6 proposals derive from these two losing families, so the proposal generator can at best select "less negative" — it cannot produce a paper-trading winner from this pool. Historical registry evidence shows profitable families existed but were never wired: e.g. London breakout retest PF 2.07 under FTMO costs (`docs/research/strategy-profiles/london_breakout_retest_2026-07-22.md`).

### #3 — Expected-move calibration fails on ALL trade-producing proposals (IS true-MFE overstates OOS by 0.79–1.52R vs 0.5R tolerance)

`data/rsi/cycle-002-review.json` → `proposals[*].expected_move_calibration` (tolerance 0.5R, basis identical in both windows: `true_mfe_r` from bar highs/lows over trade life — so it is **not** a definitional artifact):

| proposal | IS mean (R) | OOS mean (R) | delta (R) | calibrated |
|---|---|---|---|---|
| P-sq-vol/mfi62-M15 | 2.4311 | 1.6363 | −0.7948 | false |
| P-sq-vol/bw8-M15 | — | — | −1.2425 | false |
| P-dc-rsi/floor58-M15 | — | — | −1.3906 | false |
| P-dc-rsi/donch32-M15 | 3.3457 | 1.8246 | −1.5211 | false |

Interpretation: same measurement basis both sides ⇒ evidence points to a **genuine regime difference** (OOS 2026-04..10 offers ~45–55% less true move per trade than the truncated IS sample), not a bug — **but** the IS sample itself is biased (see #5: only 22% of IS bars walked), so the split between sampling bias and regime shift is unresolved. Either way, the loop's R:R input is systematically optimistic on the very quantity that drives proposal selection.

### #4 — Exit geometry: capturable reward (1.0R) cannot reach the 1.5R floor at TP1=1R (ruling b, open)

`docs/rsi/cycle-002-report.md` line 176: the loop reports **offered** true-MFE (2.43–3.35R → passes floor) vs **capturable** reward under the simulated exit model (**1.0R → fails**); Owner-lane ruling still open. With TP1 fixed at 1R, mean capturable ≈ 1.0R < floor 1.5R (`rr_floor` in review JSON: value 1.5, Owner-owned per S5.3/K7). Unless the exit model captures more (trail after TP1, partial scaling) or the floor is renegotiated, no proposal can structurally pass the exit gate. NOTE: best measured delta-exp expectancy was **+0.0916R < +0.10R bar** (`docs/rsi/cycle-002-report.md`), so even the R:R criterion currently fails on merit.

### #5 — Data coverage: only 22.01% of the IS window is walked; OOS also truncated

`data/rsi/cycle-002-review.json` → `cells[*].bars`: IS window 2024-09-06..2026-03-31 has 36,350 bars available, **8,000 used** (`bar_cap: 8000`, `bars_truncated: true`); OOS 13,568 available, 8,000 used. `scripts/rsi_cycle_runner_stageb.py` line 130 loads a single CSV `data/exports/market_bars_deep/XAUUSD_M15_full.csv`. The cycle-002 report's own limitation #3 flags the same (22.01% IS coverage; expected-move distribution rests on 8,000 bars). This biases the IS side of gap #3 and every IS-derived statistic.

### #6 — Breadth: 3 of 10 registered hypothesis families wired; 1 symbol; 1 timeframe

- Wired: `scripts/rsi_cycle_runner_stageb.py` lines 190–215 — `FAMILIES` contains exactly **3** entries (`kz-adx`, `dc-rsi`, `sq-vol`); and one of those (#1) produced zero trades.
- Registered: `docs/research/strategy-registry.md` (2026-10-25) indexes **10** hypothesis docs in `docs/edges/*-hypothesis.md`. (The task brief said "22 families" — I could **not** verify 22 anywhere in the registry; verified number is 10 registered / 3 wired / 2 productive.)
- Symbol/timeframe: `SYMBOL = "XAUUSD"` hard-coded (line 51); single bars file ⇒ 1 symbol × 1 timeframe (M15) × 6 proposals/cycle.

### #7 — The paper-trading pipeline has never fired

- Configs exist: `config/paper_ftmo_1step.yaml`, `_wave3`, `_wave5`, `_wave5_random`, `paper_ftmo_fx-eurusd-kz-seed20261103b.yaml` (5 files; e.g. `paper_ftmo_1step.yaml` dated 2026-11-08).
- `config/paper_ftmo_1step.yaml` → `strategies:` reads **"(none qualified — honest empty field; config kept as scaffold)"**.
- No forward/paper artifacts anywhere in named output dirs: `data/rsi/` contains only cycle-001/002 reviews + cycle-log.jsonl; `docs/ops/` runbooks mention no paper loop; grep for 'paper' in `data/research/experiment_ledger.jsonl` returns 0 hits. Autonomy level is proposals-only (`docs/rsi/cycle-002-report.md`).

---

## Gaps NOT on the candidate list (found during audit)

- **G-A (highest novelty): harness/session wiring defect** — detailed as #1 above. Candidate list called kz-adx a breadth problem; it is actually a harness bug making 1/3 of the pool silently invisible.
- **G-B: proposal generator derives exclusively from losing baselines** (6 proposals, all children of sq-vol / dc-rsi; review JSON `proposals`) — no mechanism to import registry families (e.g. LBO PF 2.07) into the loop.
- **G-C: IS truncation bias** feeding the calibration check (#5) — the 0.5R tolerance test judges an 8,000-bar IS sample against 36,350 available.
- **G-D: no proposal→paper transport exists at all** — beyond "never fired", there is no path artifact (no forward runner config wired to strategies, empty strategies field, no runbooks) between a qualifying proposal and a forward run (#7).

## Ranking rationale (impact on time-to-first-valid-paper-trading-winner)

1. **#1 harness bug** — cheapest fix (populate `current_session` in MarketState), unblocks 1/3 of the pool, and contaminates all breadth/selection statistics; fix before any new family work.
2. **#2 negative pool** — even with everything fixed, the current families cannot yield a winner; family import (G-B) is the only route to positive expectancy.
3. **#3/#4 calibration + exit geometry** — jointly decide whether ANY proposal can pass; #4 is a Owner ruling, #3 needs the IS bias fixed (#5) first to be interpretable.
4. **#5/#6/#7** — coverage and breadth raise quality but only pay off after 1–2 land.

## Cycle-3 first targets (top 3 gaps)

| gap | concrete first target |
|---|---|
| #1 | One-line-class fix: set `current_session` from bar timestamp in `MarketState` construction in `tournament/harness._extract_signals_from_strategy` AND `scripts/rsi_cycle_runner_stageb.py`; acceptance: OOS `session_gate_bars_under_harness_path` ≈ hand-computed 493 and kz-adx OOS trades > 0. |
| #2 | Wire ONE registry family with positive historical expectancy (London breakout retest, PF 2.07, `docs/research/strategy-profiles/london_breakout_retest_2026-07-22.md`) into `FAMILIES` and run the same IS/OOS cell; acceptance: OOS expectancy > 0R with cost model on. |
| #3+#5 | Re-run calibration after extending the F3 cache to full IS (per cycle-002 report limitation #3: extend to `htf_trend_score` → full 36,350-bar walk); recompute the four deltas on the full sample to separate sampling bias from regime shift; report to Owner for the ruling-b decision alongside #4. |

## Checks performed

- All numbers above read directly from `data/rsi/cycle-002-review.json` (schema rsi_cycle_review_v2, cycle rsi-stage-b-cycle-002), `docs/rsi/cycle-002-report.md`, `docs/specs/ayumi-rsi-v1-stage-b-draft.md` (rev 2), `scripts/rsi_cycle_runner_stageb.py`, `docs/research/strategy-registry.md`, `config/paper_ftmo_*.yaml`, and directory listings of `data/rsi`, `data/research`, `docs/ops` — at main @ b1d280c2.
- **Unverified / uncertainty:** (a) the "22 strategy families" figure from the task brief — registry shows 10 hypothesis docs; treat 22 as unconfirmed; (b) the exact cause of the calibration shortfall (sampling bias vs regime shift) is unresolved pending #5; (c) I did not execute the harness to reproduce the 0-trade behavior — evidence is the review JSON's own gate attribution plus its stated code cause.

---

## Superseded-by note (appended 2026-11-13, card 3b697ec3 close-out)

This audit was written against main @ b1d280c2. Since then, the following gaps have been RESOLVED on main and the affected rows of the ranking above are stale:

- **Gap #1 (harness session gate)** — FIXED: commits 73cd78cd + ebce4e4a (`scripts/rsi_cycle_runner_stageb.py:454` now sets `current_session`). Acceptance reproduced in cycle-003-legacy-cap (kz-adx OOS 493/370/400).
- **Cycle-3 target #2 (LBO family onboard)** — DONE: ebce4e4a (card 061d9661).
- **Cycle-3 target #3 + #5 (full-IS calibration re-adjudication)** — DONE: 2998701d.
- **Gap #4 (exit geometry / ruling b)** — RESOLVED: a687b029.
- **Gap #7 (paper pipeline never fired)** and **G-D (no proposal→paper transport)** — STILL OPEN as of this note; carried into the live backlog.
- **G-B (proposals derive only from losing baselines)** — STILL OPEN; carried into the live backlog.

Unchanged: #2 (negative pool), #3 (calibration interpretation), #6 (breadth: 1 symbol / 1 timeframe).

Verdict file: `data/reviews/3b697ec3-03a8-497b-87e2-559c78fc90f0-rin-verdict.md` (Rin, APPROVE_WITH_FOLLOWUPS).
