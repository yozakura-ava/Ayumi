# Wave-5 Demo Judging Rules (card 8a5394f9)

Mechanical demotion rules for the wave-5 cTrader demo engine. Implemented in
`src/forex_bot/demo_judge.py` (in-engine enforcement), re-derivable read-only
via `scripts/demo_judge.py`. Thresholds proposed by Ava per the card; all
tunable via `config/demo_judge.yaml`.

## Scope

- DEMO ONLY. The subsystem attaches to exactly one engine context: the
  non-blend, live-mode engine whose `ForwardTestConfig.log_dir` equals
  `logs/wave5_demo_paper` (set by `src/forex_bot/run_wave5_paper_demo.py`,
  orchestrator-owned). The blend engine (`blend_mode=True`) and all other
  contexts keep byte-identical legacy behavior (legacy heartbeat
  `data/heartbeat_trading.json`, zero demo overhead).
- Every engine hook is try/except-wrapped: a demo-subsystem failure logs a
  warning and leaves the trading path untouched.

## Frozen schema contract (mission-control UI depends on exact paths/shapes)

1. `logs/wave5_demo_paper/trades.jsonl` — one JSON object per line on fill and
   close: `{"ts", "event": "fill"|"close", "strategy", "symbol", "side",
   "lots", "entry", "exit", "pnl_usd", "balance_after", "position_id",
   "signal_id"}`. `strategy` is the candidate_id; `balance_after` is null
   (the engine does not track demo account balance); an unmappable direction
   writes side `"unknown"` rather than a silently-wrong side.
2. `data/demo_judge/state.json` — atomic write (tmp + fsync + os.replace):
   `{"updated_at", "baseline_usd", "strategies": {candidate_id: {"enabled",
   "realized_usd", "closed_trades", "wins", "hwm_usd", "dd_pct",
   "consec_losing_days", "disabled_by", "disabled_at"}}}`.
3. `data/demo_judge/receipts.jsonl` — append-only:
   `{"ts", "rule", "strategy", "evidence", "action": "disabled"|"flagged"}`.
4. `data/demo_judge/disable.json` — atomic JSON list of disabled candidate_ids;
   the engine merges it into its skip cache at each bar close. A human may add
   an id by hand — it takes effect on the next bar close without a restart.
5. `data/demo_judge/meta.json` — judge-owned sidecar (NOT part of the frozen
   contract): `first_seen_utc` and `r4_flagged_at` per candidate. Kept out of
   state.json so the frozen schema stays exactly as specified.

## Day semantics (UTC)

- A "losing day" = a UTC day with ≥1 closed trade and net pnl < 0.
- A day with no closed trades is SKIPPED: it neither counts toward R1 nor
  breaks an R1 streak.
- Trades are bucketed by the **event ts** (position close time), not the
  processing clock — so re-derivation from trades.jsonl lands every trade in
  the same UTC day the engine judged it in (the CLI reproduces engine
  decisions deterministically).
- R1 enforces on the **effective streak**: finalized losing days plus the
  in-progress day when it is already net-negative. The 5th losing day demotes
  as soon as its close lands, not a day later. The finalized streak (state
  counter) updates only at day rollover; a flat day (net 0 with ≥1 close) or
  winning day resets it.
- R5's account day ledger accumulates same-day closes in memory; today's
  closes are replayed from trades.jsonl on engine restart so the circuit
  stays honest mid-day. The ledger resets at the next UTC day.

## Rules v1 (defaults; all tunable in config/demo_judge.yaml)

- **R1 CONSEC-LOSE-DAYS (5):** 5 consecutive losing UTC days → disable the
  strategy. Skipped days don't break the streak. Evidence: effective streak.
- **R2 STRATEGY-DD (6.0% of baseline = $600 on $10k):** per-strategy realized
  drawdown from high-water mark ≥ 6% of baseline → disable. HWM starts at
  baseline; realized equity = baseline + realized_usd.
- **R3 PERF-DIVERGENCE:** ≥30 closed trades AND live win rate < (backtest
  `mean_win_rate` − 0.15) → disable. Profiles load from the run_summary.json
  files listed in config (`candidates` rows, candidate_id-keyed). Fail-open:
  if a profile file is missing or a candidate is unprofiled, R3 cannot fire
  (no receipt, no disable) — the orchestrator lands profile files post-merge.
- **R4 ZERO-SAMPLE:** ≥30 calendar days since enablement with 0 closed trades
  → ONE `action: "flagged"` receipt (never auto-disable; a quiet regime is
  legitimate). First-seen is recorded on the strategy's first fill or close.
- **R5 ACCOUNT-CIRCUIT (2.5% of baseline/day = $250):** account daily realized
  loss (sum over all strategies, current UTC day) ≥ 2.5% of baseline →
  disable ALL enabled strategies; one receipt per newly-disabled strategy plus
  one `strategy: "ALL"` receipt.

Evaluation happens in-engine at each bar close (after state update) and
immediately after every close event (trade events are sparse; R1/R2/R5 don't
wait up to 15 minutes for the next bar). Disabled entries are never
re-evaluated — enforcement latches until a human re-enables.

## Disable → skip → re-enable lifecycle

- A disable writes: state entry `enabled=false, disabled_by=<rule>,
  disabled_at=<iso>`, receipt(s), and the candidate_id into disable.json.
- The engine re-derives its skip cache at each bar close: judge-latched ids ∪
  external disable.json ids. Skipped strategies generate no signal dispatch;
  already-OPEN positions are NOT force-closed (new signals only).
- **Re-enable procedure (human/orchestrator; no restart required):**
  1. Edit `data/demo_judge/state.json`: for the candidate set `enabled=true`,
     `disabled_by=null`, `disabled_at=null`, and reset the counter that
     triggered it — `consec_losing_days=0` for R1; for R2 also set
     `hwm_usd = baseline_usd + realized_usd` (otherwise the stale drawdown
     re-triggers immediately); for R3 the divergence itself must have healed
     or the judge will re-disable on the next evaluation.
  2. Remove the id from `data/demo_judge/disable.json` (or delete the file if
     empty).
  3. Effective on the next bar close (the engine re-reads disable.json every
     bar close). If the triggering condition still holds, the judge will
     re-disable with a fresh receipt — that is correct enforcement, not a bug.

## Activation & ops notes

- `config/demo_judge.yaml` deep-merges over module defaults; a missing file is
  not an error. `enabled: false` turns the judge off for the demo engine
  (trade log + heartbeat isolation also stop — they share the gate).
- `require_log_dir: logs/wave5_demo_paper` is the second half of the
  activation gate; set it to null to gate on live_mode + non-blend alone.
- The engine restart after merge is orchestrator-owned; the wave-5 engine
  picks the subsystem up from the merged code + config with no runner changes.
- Known gap (accepted for v1): R3 profile files
  (`data/bqes2/<sprint>/run_summary.json`) are untracked data — until the
  orchestrator lands the wave-3/wave-5-confluence files, R3 fail-opens.
- Read-only auditing: `scripts/demo_judge.py` (see `--help`). It never writes
  engine state.

DELEG-REF: 8a5394f9-e51f-4bc6-8887-8a46c2221b8c
