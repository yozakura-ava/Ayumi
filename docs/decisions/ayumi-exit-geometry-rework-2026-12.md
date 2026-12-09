# Exit Geometry Rework — Raising Capturable Reward to ≥ 1.5R

Decision doc for card 4415fbf1 (sprint 2026-12-09-ayumi-directed, parallel lane).
Scope: read-only design spike. No runtime, engine-config, or exit-code changes.

Decision context: Craig ruled keep the 1.5R profit-factor floor and rework trade
exits so capturable reward can reach it. The gap audit found that with current
exit geometry capturable reward is ~1.0R, so no factory proposal passes the
exit gate.

## 1. Measured R distribution (numbers + source)

### Primary store: live demo ledger

Store: `/home/ava-agent/services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl`
(schema `tft_trade_v1`, service `wave5_live_roster`).
Window: fills 2026-11-24 → 2026-12-08 (rows: 730 total = 456 `fill` + 274 `close`).

**Honesty caveat (known defect, card 6bb67ebc): `outcome_r` is null on all 730
rows.** Derivation attempts from fill+close pairs inside the ledger:

- 270 of 274 close rows have `exit_price` null; 178 of those also lack
  entry/sl/side entirely (bare reconcile rows), 93 have entry+sl but no exit
  price, 3 fully self-contained rows are SL exits.
- Result: only 4 trades have a derivable R (all ≈ −1.0R, SL exits), plus 3
  self-contained SL rows at ≈ −1.0R. **No usable win-side distribution is
  derivable from the ledger alone.** Stated explicitly: the ledger today cannot
  answer the capturable-reward question.

### Broker-derived sample (usable)

`/tmp/ladder-deals/multiday-a/trades.json` — 30 closed trades assembled from
the cTrader deals export (`ctrader_deals_46877902_20261206T140515Z.jsonl`,
pull window 2026-12-03T21:30 → 2026-12-06T14:05 UTC, 101 deals), method per
`docs/research/ayumi-l1-tiering-multiday-2026-12-06.md` lineage (slices matched
to tracked positions by `pid`).

- 29 of 30 trades carry a derivable net R (1 partially open slice excluded).
- Entry window in sample: 2026-12-04T10:32 → 2026-12-04T21:45 UTC (one heavy
  session across GBPUSD 10, USDJPY 10, XAUUSD 7, EURUSD 3).
- **Realised R: mean −0.204, median −0.107, p10 −1.148, p25 −0.445, p75
  −0.065, p90 +0.384, min −1.194, max +1.841.**
- Win rate 24.1% (7/29); avg win +0.543R; avg loss −0.442R; gross PF ≈ 0.39.
- Slice-level best captured excursion per trade: mean +0.195R, median −0.050R,
  p90 +1.058R. Only **1 of 29** trades saw any captured slice ≥ 1.5R.
- Exit reason on all 30: `broker` (terminal-close verdict path; deal wire
  carries no close reason — card 21f19906).
- Sample net sum: −26,437 (account money units).

### Exit geometry today (from ledger fills)

- TP placement across 456 fills with sl/tp present: **TP = exactly 1.0R on 345
  fills, TP = 5.0R on 111 fills.** The dominant geometry caps capturable
  reward at 1.0R by construction — this confirms the gap audit.
- Backtest scaffolding already contains richer geometry
  (`src/forex_bot/backtest/trade_management/config.py`):
  `PartialExitConfig` default tiers `[(0.5, 1.0, True), (0.75, 2.0, False)]`
  with final ATR trail; `TrailingStopConfig` ATR ×1.5; `ExitRefinementConfig`
  (time stop 48 bars to TP1, momentum reversal exit). None of this reaches the
  live path as a ≥1.5R-capturable whole-position geometry today.

## 2. Options to reach capturable reward ≥ 1.5R

### Option A — Staged exits: TP1 at 1.0R (50%), runner trailed to 2.5R+

Replace the dominant single-TP-at-1.0R fill with: close 50% at 1.0R, move stop
to breakeven, trail the remaining 50% with ATR ×1.5 and a hard runner target
at 2.5–3.0R (uses existing `PartialExitConfig` / `TrailingStopConfig`
machinery; only tier/target numbers and the live path change).

- Capturable reward of 1.5–2.0R blended is a **DESIGN TARGET, not a measured
  expectation**. The measurement argues against optimism: best-captured
  excursion per trade has p90 ≈ 1.058R and only **1 of 29** trades in the
  broker sample captured ≥ 1.5R on any slice. Whether the staged geometry can
  lift capturable reward to ≥ 1.5R is exactly what child 2's
  `exit_variant_lab` harness must validate; nothing here claims it will.
- Explicit projection, inputs labeled (assumption ≠ measured), for the
  PF direction only: assume post-rework win rate 20% (ASSUMPTION; measured
  baseline is 24.1% at 1R TP), winners blended at 1.5R (ASSUMPTION = the
  design target itself), losers at −1.0R full SL and −0.5R breakeven-adjacent
  in equal measure (ASSUMPTION; measured avg loss is −0.442R). Under those
  assumptions gross PF ≈ (0.20×1.5) / (0.5×1.0 + 0.3×0.5) ≈ 0.46 — i.e. the
  direction is up from the measured 0.39, but nowhere near 1.5. **Treat this
  arithmetic as assumption-driven only; the authoritative number is to be
  measured by the `exit_variant_lab` harness (child 2).**
- Trade-off: smallest code delta; machinery exists; needs honest live recording
  first to validate.

### Option B — Wider fixed whole-position target (2.0–3.0R single TP)

Move the whole-position TP from 1.0R to a fixed 2.5R (the 111 fills already
carry 5.0R TPs, so the path supports non-1R targets).

- Capturable reward = 2.5R by construction (geometry), but reaching it is a
  trade-frequency assumption to be tested: the measured sample's p90 best
  captured excursion is ~1.06R and only 1/29 trades captured ≥ 1.5R, so few
  trades plausibly reach 2.5R before SL. Expected realised PF likely degrades
  vs Option A because the whole position rides to one distant target with no
  partial banked R. Magnitude: to be measured by the harness, not asserted.
- Trade-off: simplest geometry, worst drawdown profile, no partial profit.

### Option C — Pure ATR trailing stop (no fixed TP)

Trail entire position at ATR ×1.5–2.0 from entry (or from +1R breakeven lock).

- Capturable reward unbounded in theory, but the measured slice data shows
  captured tails are thin (p90 ≈ 1.058R; 1/29 trades ≥ 1.5R): the plausible
  blended winner is well below 1.5R and win rate drops vs 1R TP as trades
  round-trip through breakeven. Magnitude: to be measured by the harness.
- Trade-off: parameter-sensitive; MFE/MAE are currently not recorded
  (`mfe_r`/`mae_r` null on all ledger rows with machine-readable reasons), so
  tuning would be blind until the recording path is fixed.

## 3. Recommendation

**Option A** (staged TP1 1.0R @50% + breakeven lock + ATR-trail runner with
2.5R hard cap). Rationale: grounded in the measured distribution (winners'
captured tails exist but are thin — p90 ≈ 1.058R, 1/29 ≥ 1.5R — so staged
banking protects the 1R mass while the trail is the only mechanism that can
buy the ≥1.5R tail), reuses existing tested trade-management machinery behind
config flags, and its shadow evaluation is measurable even before live
recording is fixed (slices can be derived broker-side as in `trades.json`).
Hard honesty note for the orchestrator: **nothing in the measurement shows
Option A reaches capturable 1.5R — that is the design target child 2's
harness must confirm or refute — and under the explicit assumptions above
gross PF moves only from ~0.39 toward ~0.46.** Passing the 1.5R PF floor will
additionally require entry-selection quality work outside this card's scope.

## 4. Child-card plan (orchestrator cuts; each ≤ 2 SP)

1. **Fix close-row outcome recording (unblocks measurement).**
   Files: `scripts/rsi_v2/exit_ledger.py`, `scripts/rsi_v2/live_emission.py`.
   AC: after deploy, ≥90% of new `close` rows in `tft_trade_v1.jsonl` over a
   48h demo window carry non-null `outcome_r` and `exit_price`.
2. **Exit-variant backtest harness.**
   Files: `src/forex_bot/backtest/trade_management/config.py` (presets only),
   new script `scripts/rsi_v2/exit_variant_lab.py` (planned-as-new).
   AC: one command replays ≥100 demo-window trades under variants
   {1R-fixed baseline, Option A staged+trail, Option B 2.5R fixed, Option C
   ATR trail} and emits a JSON report with per-variant PF, win rate, avg R —
   this harness is the authority on whether any option reaches capturable
   ≥ 1.5R and what PF it delivers; this doc's projections are assumptions only.
3. **Implement staged-exit preset behind a default-off flag.**
   Files: `src/forex_bot/backtest/trade_management/partial_exit.py`,
   `trailing_stop.py`, `config.py`.
   AC: unit tests cover TP1@1R-50% + BE lock + ATR×1.5 trail + 2.5R runner
   cap, and live behaviour is byte-identical while the flag is off.
4. **Shadow evaluation on the demo roster.**
   Files: read-only analytics over
   `/home/ava-agent/services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl`,
   report at `docs/research/ayumi-exit-shadow-eval-<date>.md`.
   AC: after ≥5 demo sessions with the preset shadow-scored (no live orders
   changed), the report states measured capturable reward per winner vs the
   ≥1.5R objective with counts and honesty caveats.
5. *(Dependency note)* Child 4 needs child 1 landed; child 3 needs child 2's
   variant comparison to fix the runner target (2.5R vs 3.0R).

## Sources & checks

- Ledger inspected directly (730 rows counted, null counts per field stated).
- Broker deals export + `trades.json` read directly; R recomputed independently
  from slice fields and cross-checked against per-trade `R` values (matched).
- Exit geometry confirmed from ledger fill rows (tp_R histogram) and
  `trade_management/config.py` defaults read on disk (main @ a963e9ca).
- No workboard calls, no service control, no trading-code/config/ledger edits,
  no push. This doc is the only tracked change in this worktree.

DELEG-REF: 4415fbf1-863b-4b0c-b05d-f00b1e5438a8
