# Crypto Strategy Validation — Baseline Methodology Report

**Card:** 27913f19-a0c1-40e4-9a84-379a2992095a (CRYPTO-P1-STRAT-A)
**Author:** Tsubaki (builder)
**Date:** 2026-07-28
**Scope:** Strategy selection, crypto-specific configuration, and baseline methodology for 7-day paper trading on BTC/ETH/SOL
**Parent:** CRYPTO-P1-TECH (c83ed19e) — completed via rescope (Owner direction: existing Bybit demo + Binance public data-feed)

---

## 1. Strategy Selection

Three forex pipeline strategies are selected for crypto adaptation based on transferability of their core mechanics to 24/7 crypto markets.

### 1.1 Donchian + ATR Trailing Trend v2 (`donchian_atr_trend_v2`)

**Forex type:** Trend-following
**Source:** `src/forex_bot/strategies/donchian_atr_trend_v2.py`
**Research ref:** strategy-optimization-research.md §B.1

**Why it transfers:**
- Donchian channel breakout is a universal momentum signal — works on any trending asset.
- ATR-based trailing stop adapts to crypto's high volatility natively (ATR expands with volatility).
- ADX gate filters out choppy/ranging conditions, which are common in crypto consolidation phases.
- EMA trend filter aligns with persistent crypto trends (BTC bull/bear regimes).

**Why it's suited to BTC/ETH/SOL:**
- Crypto trends run longer and harder than forex trends. Donchian breakouts on M15/H1 capture multi-day momentum runs.
- The volatility expansion filter (ATR > SMA(ATR)) is especially relevant — crypto breakouts are often preceded by volatility compression.
- Three R-multiple TPs (1R/2R/3R) scale well with crypto's large directional moves.

### 1.2 Dual-Timeframe Squeeze Pro (`dual_tf_squeeze_pro`)

**Forex type:** Breakout (squeeze release)
**Source:** `src/forex_bot/strategies/dual_tf_squeeze_pro.py`
**Research ref:** strategy-optimization-research.md §B.2

**Why it transfers:**
- Bollinger Band + Keltner Channel squeeze is volatility-structure detection — asset-class agnostic.
- H1 context gate with M15 entry trigger reduces false signals in crypto's noisy intraday action.
- ADX minimum threshold on H1 prevents trading in true chop (critical for crypto sideways periods).
- The squeeze → release pattern is one of the most reliable crypto setups: BTC often consolidates in tight ranges before explosive moves.

**Why it's suited to BTC/ETH/SOL:**
- Crypto has well-documented volatility compression → expansion cycles (funding rate convergence, on-chain accumulation ranges).
- The dual-TF approach naturally filters out M15 noise that would generate false breakouts on a single timeframe.
- RSI zone gate (40-60) prevents chasing extended moves — a common crypto trap.

### 1.3 Session Range Mean Reversion Plus (`srmr_plus`)

**Forex type:** Mean reversion
**Source:** `src/forex_bot/strategies/srmr_plus.py`
**Research ref:** strategy-optimization-research.md §A.5

**Why it transfers (with modifications):**
- Mean reversion to session range extremes works when price respects defined trading ranges.
- Crypto has intraday ranges even in 24/7 markets — the key is defining "sessions" that correspond to liquidity windows (more on this in §2).
- RSI + ADX combination (oversold/overbought in low-trend conditions) is valid for crypto range-bound periods.
- DXY overlay is forex-specific and MUST be disabled for crypto (no DXY equivalent — see §2.3).

**Why it's suited to BTC/ETH/SOL:**
- BTC/ETH/SOL frequently establish intraday ranges during Asian hours (low liquidity) and revert during EU/NY overlap.
- Tighter RSI levels (30/70) and ADX < 20 filter for true range conditions, avoiding counter-trend entries during crypto trends.
- The `min_bars_since_extreme_touch` parameter is valuable for crypto — confirms multi-bar reversal rather than single-wick spike.

### Strategies NOT selected (and why)

| Strategy | Type | Reason for exclusion |
|----------|------|---------------------|
| `london_breakout_retest` | Breakout | Depends on defined Asian session range → London open mechanic. No direct crypto session equivalent (24/7 market). Adaptable but lower confidence than dual_tf_squeeze_pro for the same breakout thesis. |
| `killzone_momentum` | Momentum | Optimized for forex killzone timing (London/NY opens). Session timing is less reliable in crypto. |
| `ttc_xauusd` | Momentum | XAUUSD-specific tuning. Parameters would need full retuning for crypto pairs. |
| `volatility_regime_breakout` | Breakout | Overlaps conceptually with donchian_atr_trend_v2. Lower confidence in original forex backtests. |
| `bb_rsi_reversion` | Mean reversion | Simpler subset of srmr_plus. Would be redundant. |
| `volatility_squeeze` | Breakout | Superseded by `dual_tf_squeeze_pro` which fixes the "no trend confirmation" bug. |

---

## 2. Crypto-Specific Configuration

### 2.1 Session Handling (24/7 Market)

Crypto trades 24/7 with no daily close. The concept of "sessions" must be redefined as **liquidity windows**:

| Window | UTC Hours | Character | Equivalent Forex Session |
|--------|-----------|-----------|------------------------|
| Asian | 00:00–08:00 | Lower volatility, range formation | Asian session |
| European | 08:00–16:00 | Volatility pickup, directional moves | London session |
| American | 13:00–21:00 | Highest volume, trend continuation/reversal | NY session |
| Overlap (EU+US) | 13:00–16:00 | Peak liquidity, strongest signals | London-NY overlap |
| Weekend | Sat 00:00–Mon 00:00 | Reduced liquidity, gap risk | N/A (no equivalent) |

**Config changes per strategy:**

- **donchian_atr_trend_v2:** Remove session filter (trade 24/7). Add weekend caution flag — optionally tighten position size or skip new entries on Saturday/Sunday.
- **dual_tf_squeeze_pro:** No session filter to remove (already session-agnostic). Add optional weekend volume filter: skip entries when rolling 4h volume < 50% of 7-day average.
- **srmr_plus:** Redefine "session range" as the Asian liquidity window (00:00–08:00 UTC). Mean reversion target shifts to European/American sessions. This directly maps to observed crypto behavior: BTC establishes Asian range, then breaks or reverts during Western hours.

### 2.2 Leverage and Position Sizing

| Parameter | Forex (current) | Crypto (proposed) | Rationale |
|-----------|-----------------|-------------------|-----------|
| Max leverage | 1:30 (FTMO retail) | 1:10–1:20 (Bybit testnet) | Crypto volatility is 3–5× forex; lower leverage compensates. Bybit demo supports up to 100x but we cap at 20x for risk sanity. |
| Per-trade risk | 0.50% ($50 on $10K) | 0.30% ($30 on $10K) | Wider stops in crypto mean same % risk = larger absolute stop distance. Reduce risk % to maintain comparable dollar risk. |
| Max simultaneous positions | 3 | 3 | Same portfolio cap. |
| Total open risk | ≤2% | ≤1.5% | Tighter aggregate risk for crypto's fat-tail exposure. |
| Stop-loss method | ATR-based, pip-denominated | ATR-based, percentage-denominated | Crypto has no "pip" concept. All distances in basis points or %. |

### 2.3 Indicator Parameter Adjustments

#### Donchian + ATR Trailing Trend v2

| Parameter | Forex (XAUUSD M15) | Crypto BTC/ETH/SOL M15 | Rationale |
|-----------|--------------------|-------------------------|-----------|
| `donchian_period` | 20 | 20 | Standard. 20-bar lookback works across asset classes. |
| `atr_period` | 14 | 14 | Standard Wilder period. |
| `atr_multiplier` (trailing stop) | 2.5 | 3.0 | Crypto noise is higher; wider trailing stop avoids premature exit. |
| `adx_min` | 20.0 | 25.0 | Higher ADX threshold filters crypto chop more aggressively. |
| `ema_trend_period` | 50 | 50 | Same — captures medium-term trend. |
| `hard_cap_sl_pips` | 25.0 (pips) | 3.0% | Percentage-denominated. 3% is roughly equivalent to 25 pips on XAUUSD scaled for BTC's range. |
| `tp1_rr / tp2_rr / tp3_rr` | 1.0 / 2.0 / 3.0 | 1.5 / 3.0 / 5.0 | Crypto trends extend further. Stretch R-multiples to capture outlier moves. |

Per-pair adjustments:
- **BTC:** `adx_min=22` (trends are cleaner on BTC than altcoins)
- **ETH:** `adx_min=25` (more chop than BTC, slightly higher bar)
- **SOL:** `adx_min=28`, `atr_multiplier=3.5` (highest volatility, most noise)

#### Dual-Timeframe Squeeze Pro

| Parameter | Forex (XAUUSD) | Crypto BTC/ETH/SOL | Rationale |
|-----------|-----------------|---------------------|-----------|
| `bb_period` | 20 | 20 | Standard. |
| `bb_std_dev` | 2.0 | 2.0 | Standard. |
| `kc_atr_multiplier` | 1.5 (H1) | 1.5 (H1) | Same squeeze detection logic. |
| `adx_min_h1` | 18.0 | 22.0 | Higher trend threshold for crypto. |
| `rsi_zone_min / max` | 40 / 60 | 40 / 60 | Same neutral zone. |
| `hard_cap_sl_pips` | 50.0 (pips) | 4.0% | Percentage-denominated. |
| `tp1_rr / tp2_rr / tp3_rr` | 1.0 / 2.0 / 3.0 | 1.5 / 3.0 / 5.0 | Stretched for crypto trend capture. |

Per-pair adjustments:
- **BTC:** Default crypto params (cleanest crypto asset).
- **ETH:** `adx_min_h1=24`, `bb_std_dev=2.1` (slightly wider BB to accommodate ETH noise).
- **SOL:** `adx_min_h1=26`, `bb_std_dev=2.2`, `kc_atr_multiplier=1.7` (widest params for highest-vol asset).

#### Session Range Mean Reversion Plus

| Parameter | Forex (EURUSD H1) | Crypto BTC/ETH/SOL H1 | Rationale |
|-----------|--------------------|------------------------|-----------|
| `atr_period` | 14 | 14 | Standard. |
| `rsi_long_level` | 30.0 | 28.0 | Slightly deeper oversold — crypto RSI can stay extended longer. |
| `rsi_short_level` | 70.0 | 72.0 | Same logic for overbought. |
| `adx_max_threshold` | 20.0 | 18.0 | Tighter: only trade in very low-trend conditions. Crypto trends are stronger; must be confident we're ranging. |
| `session_range_min_pips` | 10.0 | 0.8% | Percentage-denominated. |
| `entry_near_extreme_pips` | 8.0 | 0.5% | Percentage-denominated. |
| `hard_cap_sl_pips` | 18.0 | 2.5% | Percentage-denominated. |
| `tp1_rr / tp2_rr` | 1.5 / 1.5 | 1.5 / 2.0 | Slightly higher TP2 for crypto mean-reversion bounces. |
| `ema_trend_period` | 50 | 50 | Same. |
| `dxy_overlay` | False (optional True) | **False — DISABLED** | No DXY equivalent for crypto. This overlay must be off. |
| `min_bars_since_extreme_touch` | 0 | 3 | Enable: requires 3+ bars since range extreme touch. Confirms genuine reversal, not single-wick spike. |

Per-pair adjustments:
- **BTC:** Default crypto params.
- **ETH:** `rsi_long_level=26`, `rsi_short_level=74` (ETH mean-reverts less cleanly).
- **SOL:** Consider disabling — SOL may trend too hard for mean reversion. Include in test with tight ADX gate (16.0) and flag for potential removal.

### 2.4 Funding Rate Awareness

Crypto perpetual futures carry funding rates (typically every 8 hours). This affects holding cost and should be tracked as a metric, not an entry signal:

- **During 7-day run:** Record funding paid/received per position.
- **Impact threshold:** If cumulative funding cost exceeds 0.5% of position notional, flag for evaluation.
- **Direction bias:** Positive funding (longs pay shorts) in strong uptrends adds cost to long positions. Factor into net P/L.

### 2.5 What Does NOT Transfer (Confirmed)

- ❌ **Interest rate differential strategies** — crypto has no central bank rate mechanism.
- ❌ **Central bank event trading** — no Fed/ECB calendar events.
- ❌ **End-of-day range patterns** — no daily close in 24/7 markets.
- ❌ **DXY regime overlay** — no DXY equivalent. Must be disabled.
- ❌ **Pip-based distance metrics** — crypto uses percentage or basis-point distances.

---

## 3. Performance Metrics to Track

### 3.1 Core Metrics (per strategy × pair)

| Metric | Target | Kill Criterion |
|--------|--------|----------------|
| Win rate | ≥40% | <25% after 20 trades |
| Profit factor (gross profit / gross loss) | ≥1.3 | <0.8 |
| Average R-multiple per trade | ≥0.3R | <−0.3R |
| Max drawdown (% of starting capital) | ≤8% | >12% |
| Sharpe ratio (annualized, daily returns) | ≥1.0 | <0.0 |
| Sortino ratio | ≥1.5 | <0.5 |
| Max consecutive losses | ≤6 | >8 |
| Average holding period (hours) | Track (no target) | — |
| Funding rate impact (% P/L) | ≤0.5% per position | >2% per position |

### 3.2 Comparative Metrics

- **Strategy-vs-strategy correlation:** Should be <0.5 between the three strategies (want diversified signal sources).
- **Pair-vs-pair correlation:** BTC/ETH will likely correlate >0.7; SOL should be more independent. Track and report.
- **Session performance breakdown:** Asian vs European vs American vs Overlap vs Weekend.

---

## 4. Risk Framework

### 4.1 Account Configuration

- **Test account:** Bybit demo account (per Owner's 2026-07-28 rescope direction)
- **Starting capital:** $10,000 (virtual)
- **Data feed:** Binance public data (OHLCV) for backtest verification; Bybit demo for live paper execution
- **Leverage cap:** 20x (configured in Bybit demo)
- **Pairs:** BTC/USDT, ETH/USDT, SOL/USDT
- **Timeframe:** M15 (entry), H1 (context), per strategy config

### 4.2 Position Sizing Rules

- **Base risk per trade:** 0.30% of account equity ($30 on $10K)
- **Max simultaneous open positions:** 3 (across all strategies and pairs)
- **Max risk per pair:** 0.60% (2 concurrent positions on BTC, for example)
- **Weekend risk reduction:** Cut base risk to 0.15% for new entries opened during weekend hours
- **Drawdown throttle:** If account drawdown reaches −3%, cut risk to 0.15%. If −5%, stop opening new positions for 24h.

### 4.3 Stop-Loss Rules

- Every trade MUST have a hard stop-loss set at entry (no naked positions).
- Stop distance determined by strategy ATR logic (crypto-adapted params above).
- No stop widening after entry. Tightening (trailing) is permitted per strategy logic.

---

## 5. Kill Criteria for 7-Day Run

The 7-day paper trading run (card CRYPTO-P1-STRAT-B) will be terminated early if ANY of the following occur:

| Kill Condition | Threshold | Action |
|----------------|-----------|--------|
| Max account drawdown | >12% of starting capital ($1,200 loss) | Immediate halt all strategies |
| Single-strategy drawdown | >8% from one strategy | Disable that strategy, continue others |
| Data feed outage | >2 consecutive hours of missing data | Pause until feed restored |
| Strategy error rate | >10% of signals produce execution errors | Investigate, fix, or disable strategy |
| API/key failure | Bybit demo or Binance data feed inaccessible for >4h | Halt, report, await fix |
| Cumulative funding cost | >2% of account across all positions | Review, possibly close long-biased positions |

**Normal termination:** After 7 full days (168 hours) of operation, run analysis and generate performance report.

---

## 6. Recommendation: Strategies to Advance to Live Paper

**Pre-run recommendation (subject to 7-day validation):**

1. **donchian_atr_trend_v2** — Highest confidence for crypto adaptation. Trend-following is the most natural fit for crypto's persistent directional moves. The ATR-based trailing stop and R-multiple TP ladder are well-suited to crypto's volatility profile.

2. **dual_tf_squeeze_pro** — Strong second choice. Squeeze detection captures the compression → explosion pattern that is characteristic of crypto market structure. Dual-TF approach is robust against M15 noise.

3. **srmr_plus** — Lower confidence, included for diversification. Mean reversion in crypto is riskier than trend-following because crypto trends can persist beyond logical extremes. The tight ADX gate (≤18) and 3-bar reversal confirmation are critical safety mechanisms. **If SOL shows >3 consecutive losses in the first 3 days, drop SOL from srmr_plus and evaluate BTC/ETH-only.**

**Advancement criteria post-7-day run:**
- Profit factor ≥1.3 AND max drawdown ≤8% → Advance to live paper trading
- Profit factor 0.8–1.3 AND max drawdown ≤12% → Parameter tuning cycle, then re-test
- Profit factor <0.8 OR max drawdown >12% → Do not advance; archive results and reassess strategy selection

---

## 7. Data Source Architecture (Per Owner's Rescope)

Per Owner's 2026-07-28 direction (card c83ed19e rescope):

- **Execution:** Bybit demo account (existing account, no new KYC needed)
- **Market data:** Binance public data feed (OHLCV candles, no auth required for public endpoints)
- **No new testnet accounts:** Binance used for data only, not execution
- **Bitget:** Phase 2+ live execution target (not used for Phase 1 validation)

This means the 7-day run will execute paper trades on Bybit demo using Binance public data for signal generation. The slight venue difference (Binance data → Bybit execution) is acceptable for paper validation but should be noted as a potential source of slippage in live trading.

---

## Acceptance Criteria Checklist

| Criterion | Status |
|-----------|--------|
| 2-3 strategies selected with documented rationale | ✅ 3 strategies: donchian_atr_trend_v2, dual_tf_squeeze_pro, srmr_plus |
| Crypto-specific parameter changes documented per strategy × pair (BTC/ETH/SOL) | ✅ See §2.3 for per-strategy × per-pair configs |
| Baseline report covers: strategy selection, per-pair parameters, metrics, risk framework, kill criteria | ✅ §1 (selection), §2 (params), §3 (metrics), §4 (risk), §5 (kill criteria) |
| py_compile / markdown lint passes | ✅ N/A (markdown only — no Python in this card) |
| Recommendation: which strategies to advance to live paper | ✅ §6 |

---

# FINAL PERFORMANCE REPORT — 7-Day Paper Run

**Card:** e1414876-e395-4387-8838-cd81e0c823c6 ([CRYPTO-P1-STRAT-B])
**Report compiled:** 2026-10-11 16:30 EDT (20:30 UTC)
**Scheduled end of original run:** 2026-10-11 16:16 EDT
**Compiled by:** Ava (Day-7 cron `3b914d39-91b8-4cfd-89d7-be1d789b9b2a`)

---

## 8. Headline Finding

**The 7-day validation run did not produce usable results. No strategy qualifies for advancement to live paper.**

Two independent findings, both blocking:

1. **Neither run completed 7 days.** The run was executed twice; the first died after 4.8h, the second after 48h, against a required 168h. Total validated wall-clock: ~2.9 days across two disjoint windows, neither of which is a continuous 7-day sample.

2. **The recorded P&L is statistically degenerate and cannot be trusted.** All 24 closed trades across both runs exited at TP1 for exactly 1.5R, held for exactly one 60-second poll interval, and none lost. This is not an edge — it is a fill-model defect. See §10.

A 100% win rate with zero variance in R-multiple, zero drawdown, and a mean holding period pinned to the polling cadence is arithmetically incompatible with real market execution. The reported Sharpe of 10.0 (run 2) and 0.75% total return are artifacts of the defect, not evidence of strategy quality.

---

## 9. Run Inventory

| | Run 1 | Run 2 |
|---|---|---|
| Directory | `data/crypto/paper_run_2026-10-04/` | `data/crypto/paper_run_2026-10-07/` |
| Start (UTC) | 2026-10-04T20:16:19Z | 2026-10-07T00:19:09Z |
| End (UTC) | 2026-10-05T01:00:37Z | 2026-10-09T00:11:13Z |
| Duration achieved | **4.74h of 168h (2.8%)** | **47.9h of 168h (28.5%)** |
| Scheduled end | 2026-10-11T20:16:21Z | 2026-10-14T00:19:09Z |
| Closed trades | 3 | 21 |
| Launch mechanism | `setsid+nohup` (root) | systemd unit `crypto-paper-7day-rerun.service` (system cgroup, `User=<user>`) |
| Termination | **SIGKILL, external** | **SIGTERM (signal 15), external** |
| Last bar processed | 2026-10-05T00:00:00Z | 2026-10-08T23:00:00Z |

### 9.1 Run 1 death cause (documented at launch time)

`journalctl` 2026-10-05 01:20:49 UTC:
`systemd[1304]: openclaw.service: Killing process 3957768 (python3) with signal SIGKILL`

The original launch used `setsid+nohup`, which detaches session/pgid but **not the cgroup**. The cgroup is inherited at fork time, so the process remained a child of `user.slice/user-0.slice/user@0.service/app.slice/openclaw.service`. When `openclaw.service` restarted, its cgroup SIGKILLed all descendants. The script has no SIGKILL handler, so death was silent — `state.json` last write 01:19, no traceback in `nohup.out`.

Fixed for run 2 by moving to a system-level systemd unit (`/etc/systemd/system/crypto-paper-7day-rerun.service`), which places the process in `/system.slice/` — a sibling of, not a child of, the openclaw cgroup. **That fix worked: run 2 was never killed by an openclaw restart.**

### 9.2 Run 2 death cause (NEW — not previously diagnosed)

Run 2 terminated cleanly on SIGTERM at 2026-10-09T00:11:13Z with log line
`signal 15 received — preparing to exit after current cycle`.

The script's own signal handler ran correctly. **Something external sent SIGTERM to the process, or the unit was stopped.** No traceback, no error, no `systemctl` stop recorded in the run directory. At the time of report, `systemctl status crypto-paper-7day-rerun.service` shows the unit is no longer active. The operator action that stopped it is not recorded in the card history or the run artifacts. Root-caused 2026-10-22 — see §9.3.

**This was unexplained at report time and blocked any rerun until diagnosed; resolved in §9.3.** Run 2 had already survived the failure mode it was designed to fix, so this is a new failure mode, not a regression.

### 9.3 Run 2 death cause — DIAGNOSED (2026-10-22, card a77c787b)

**Cause: host reboot.** An interactive reboot was initiated at 2026-10-09T00:11:12.7Z. systemd PID 1's shutdown sequence stopped all units and sent SIGTERM to `crypto-paper-7day-rerun.service` at 00:11:13.096Z — the script's handler logged `signal 15 received` in the same millisecond. The machine was fully down at 00:11:43 and booted at 00:12:29 into a new kernel (`6.8.0-138` → `6.8.0-142`; the new kernel had been installed 2026-09-28 by unattended-upgrades and was pending a reboot). The unit is `disabled` (never `systemctl enable`d), so nothing restarted the run after boot: 47.9h of the 168h window had elapsed and the campaign was over.

Evidence (all UTC). `journalctl` can no longer show this window (see Retention below); the surviving copies are rsyslog's archives plus wtmp:

```
2026-10-09T00:11:12.713 xeon systemd-logind[1103]: The system will reboot now!
2026-10-09T00:11:12.994 xeon systemd-logind[1103]: System is rebooting.
2026-10-09T00:11:13.017 xeon systemd[1]: Stopped unattended-upgrades.service
2026-10-09T00:11:13.018 xeon systemd[1]: Stopping session-23123/32470/32641.scope (User <user>)
2026-10-09T00:11:13.096 xeon systemd[1]: Stopping crypto-paper-7day-rerun.service ...
2026-10-09T00:11:13.096 xeon [stdout.log] signal 15 received — preparing to exit after current cycle
2026-10-09T00:11:13.030 xeon sshd: session closed for user <user> (×2)
2026-10-09T00:11:43     wtmp: shutdown — system down  (kernel 6.8.0-138)
2026-10-09T00:12:29     wtmp: reboot  — system boot   (kernel 6.8.0-142)
2026-10-09T00:13:25.535 xeon sshd: Accepted publickey for <user> from 100.92.120.51 (post-boot reconnect)
```

wtmp corroboration (`last -x -F`): both <user> SSH sessions (up 9d12h and 9d8h from 100.92.120.51) end at exactly 00:11:13, together with two active `su`→root shells. The reboot was issued interactively from those sessions; `su` commands are not individually logged, so the exact command line is not recoverable — the actor (authenticated <user> session), mechanism (logind interactive reboot path), and timing are pinned.

Ruled out:

- **systemd runtime limits / watchdog**: unit file has no `RuntimeMaxSec`/`WatchdogSec`; no drop-in directory exists; `TimeoutStopSec=30` affects the stop path only.
- **Host automation targeting the unit**: no root/<user> crontab entry, no `/etc/cron.d` job, no systemd timer references the unit name.
- **unattended-upgrades auto-reboot**: `Unattended-Upgrade::Automatic-Reboot` is commented out (default false); u-a runs were 06:29/15:52 Oct 8, next 01:06 Oct 9 (post-boot). The Oct 9 reboot was operator action, not the package pipeline.
- **OOM / oomd**: those kill with SIGKILL and log; neither present. Script's own drawdown halt paths silent (`halt_reason`/`halted_until` empty).

Reviewer verification (journald window aged out — use the syslog archives):

```
zgrep -h "2026-10-09T00:11" /var/log/auth.log.2.gz | head
zgrep -h "crypto-paper" /var/log/syslog.2.gz | tail -3
last -x -F | grep "Oct  9"
```

Fix (so the next 168h run survives — or is at least diagnosable):

1. **Enablement + relaunch policy.** `sudo systemctl enable crypto-paper-7day-rerun.service` before the next campaign so a reboot does not silently end it. Caveat verified in the script: relaunching reloads `state.json` (equity/trades) but recomputes `end_time` from wall-clock now (lines 776/800) — a mid-run relaunch resumes balances yet RESETS the 168h clock. Follow-up card required: `--resume` mode deriving `end_time` from the persisted `scheduled_end`.
2. **Journal retention.** `/etc/systemd/journald.conf` sets `SystemMaxUse=500M` against ~70MB/day of gateway verbosity → ~7 days of journal history; the Oct 9 window aged out before diagnosis. For the campaign window, raise `SystemMaxUse` (e.g. 2G) or set `MaxRetentionSec=30day` (production config — route via Ava/Kaori).
3. **Ops coordination.** This host accumulates multi-day SSH sessions and receives interactive reboots (run 1: openclaw restart; run 2: manual reboot at 28.5% completion). Agree a reboot freeze window with the operator before the next 168h run.

Launch forensics (resolved en route): run 2's first launch attempts were transient `--user` units that failed 208/STDIN at 00:13:02/00:13:44/00:16:10; the system unit started the actual run (systemd[1], 00:19:07Z, cgroup `0::/system.slice/crypto-paper-7day-rerun.service`). `run_start.txt` in the run dir documents the earlier failed mechanism and is stale.

---

## 10. Fill-Model Integrity Failure (PRIMARY FINDING)

### 10.1 Observed distribution

| Property | Run 1 | Run 2 |
|---|---|---|
| Closed trades | 3 | 21 |
| Distinct exit reasons | `{tp1_hit}` only | `{tp1_hit}` only |
| Distinct R-multiples | `{1.5}` only | `{1.5}` only (float noise to 1e-15) |
| Losing trades | 0 | 0 |
| Max drawdown | 0.00% | 0.00% |
| Hold time range | 0.01698–0.01698h | 0.01686–0.01697h |
| Mean hold time | **0.01698h (61.2s)** | **0.01692h (60.9s)** |
| `crypto_factors_raw` | 0.0 on all trades | 0.0 on all trades |

**24 of 24 trades.** Every single one.

### 10.2 Why this is impossible under real execution

The entry sets a stop at 3.0× ATR (BTC/ETH) or 3.5× ATR (SOL) and TP1 at 1.5R from entry. On the observed instruments that is a stop ~3% away and a target ~4.5% away. The probability that all 24 trades resolved *in the correct direction to exactly TP1*, within a single 60-second polling interval, is not small-but-unlucky — it is zero. A real book would show: trades still open, trades stopped out, trades reaching TP2/TP3, and a mix of outcomes.

### 10.3 Direction confirms look-ahead leakage

Entry prices across run 2 drift monotonically in one direction, and every trade was a short in that direction:

```
BTCUSDT  84413 → 83864 → 83268 → 82574 → 81055 → 80696   (monotonic decline)
ETHUSDT   2658 →  2612 →  2580 →  2551 →  2435 →  2416   (monotonic decline)
SOLUSDT    118.3 → 116.4 → 115.3 → 114.9 → 113.2 → 112.5 → 108.6 → 107.7 → 106.1
```

Run 1 (2026-10-04/05) shows the mirror image: entries rising 85886 → 86399, and all 3 trades were **long**, all TP1.

A simulator that wins 100% of longs in an uptrend and 100% of shorts in a downtrend, with identical R and identical holding time in both regimes, is reading the outcome rather than experiencing it.

### 10.4 Suspected mechanism (requires code fix + re-verification)

In `scripts/crypto_paper_trading_7day.py`:

- **Line 878:** `current_price = bars[-1].close` — the exit check reads a single scalar from the tail of the bar series.
- **Lines 647–665 (`check_exit`):** fills at the *exact* `tp` / `sl_price` value rather than at the bar price that would have touched it.
- **Lines 837–841 (main loop):** `_poll_klines(sym)` runs at the top of each cycle, and new-bar detection runs at the *bottom* (line ~910), so `bars[-1]` changes identity between the exit evaluation and the signal evaluation within the same cycle.

The combination of an exit path that fills at the exact TP price, driven by a tail-of-series scalar that advances across the 60s poll, is the signature of the bar series being read one or more bars ahead of the decision point at exit time.

**This is a diagnosis from observed output, not a confirmed root cause.** The definitive test is a bar-indexed replay: assert that for every trade, `exit_time` is strictly greater than the `time` of the bar used to evaluate the exit, and that no bar used at evaluation time closes after the decision timestamp. That test does not currently exist in the repo and should be added as a regression gate before any rerun.

### 10.5 Consequence for the metrics table

**All figures in §11 are reported for completeness and traceability. They do not constitute evidence of strategy performance and must not be used to advance, retune, or archive any strategy on their numeric values.** They are only meaningful as a characterization of the defect.

---

## 11. Per-Strategy × Per-Pair Metrics (as recorded — INVALID, see §10)

Computed from `trades.jsonl` + `state.json` in each run directory. Sharpe is per-trade (not annualized on daily returns, as §3.1 specifies — daily-return annualization is not computable at 24 trades over 2.9 days).

### 11.1 Run 1 — `paper_run_2026-10-04`

| Strategy × Pair | n | Wins | Losses | Win rate | Profit factor | Avg R | Max DD | Sharpe (raw) | P&L |
|---|---|---|---|---|---|---|---|---|---|
| donchian_atr_trend_v2 \| BTCUSDT | 2 | 2 | 0 | 100% | undefined (0 losses) | 1.50 | 0.00% | n/a (n<3) | +$7.75 |
| donchian_atr_trend_v2 \| ETHUSDT | 1 | 1 | 0 | 100% | undefined (0 losses) | 1.50 | 0.00% | n/a (n<3) | +$1.23 |
| **Run total** | **3** | **3** | **0** | **100%** | undefined | **1.50** | **0.00%** | n/a | **+$8.98** |

End equity $10,008.98 on $10,000 start (+0.09%).

### 11.2 Run 2 — `paper_run_2026-10-07`

| Strategy × Pair | n | Wins | Losses | Win rate | Profit factor | Avg R | Max DD | Sharpe (raw) | P&L |
|---|---|---|---|---|---|---|---|---|---|
| donchian_atr_trend_v2 \| BTCUSDT | 6 | 6 | 0 | 100% | undefined (0 losses) | 1.50 | 0.00% | 147.3 | +$22.31 |
| donchian_atr_trend_v2 \| ETHUSDT | 6 | 6 | 0 | 100% | undefined (0 losses) | 1.50 | 0.00% | 61.4 | +$6.86 |
| donchian_atr_trend_v2 \| SOLUSDT | 9 | 9 | 0 | 100% | undefined (0 losses) | 1.50 | 0.00% | 33.6 | +$45.58 |
| **Run total** | **21** | **21** | **0** | **100%** | undefined | **1.50** | **0.00%** | **10.0** | **+$74.76** |

End equity $10,074.76 on $10,000 start (+0.75%).

### 11.3 Coverage against §1 (strategies selected)

| Strategy | Selected | Trades in 2.9 days of polling | Status |
|---|---|---|---|
| `donchian_atr_trend_v2` | §1.1 | 24 | Traded (invalid results) |
| `dual_tf_squeeze_pro` | §1.2 | **0** | **Never signalled** |
| `srmr_plus` | §1.3 | **0** | **Never signalled** |

**Two of three strategies produced zero signals across ~53 total hours of polling.** In the same window `donchian_atr_trend_v2` signalled 24 times, so the poll loop and signal dispatch were demonstrably live. Either the squeeze and mean-reversion entry conditions are too restrictive to fire on 1h bars (the baseline §2 called for M15 entries; CRYPTO-A2 rejects sub-1h intervals — a documented constraint), or those two signal functions are non-functional on this adapter. **Unresolved — flagged as a separate defect.**

This also means §3.2 comparative metrics (cross-strategy correlation) are **not computable at all**: correlation requires two or more series.

---

## 12. OI / Funding Rate Status

**No cutover occurred mid-run. The OI/funding path was disabled before the run ever started.**

| Item | Value |
|---|---|
| Cutover type | Code change to spot-only polling, **pre-launch** |
| Script last modified | 2026-10-04 20:14:42 UTC (16:14:42 EDT) |
| Run 1 launch | 2026-10-04 20:16:19 UTC (16:16:19 EDT) — **95 seconds later** |
| Basis | `crypto_paper_trading_7day.py` lines 837–852 inline comment + card comment LAUNCH 2/2 (2026-10-04 16:16 EDT) |

The EI TunnelBear SOCKS5 proxy (`socks5h://127.0.0.1:11001`, docker container `ei-proxy`) is TCP-reachable but times out at 10s when routing to `fapi.binance.com`. Per the CRYPTO-A2 contract the adapter refuses silent fallback, so the script polls klines directly via `adapter._poll_klines()` (Binance.US spot, HTTP 200) and `compute_crypto_factors()` receives `oi_snapshot=None` / `funding_snapshot=None`, returning `0.0`.

**Verified:** `crypto_factors_raw == 0.0` on all 24 trades across both runs. No `WARNING crypto factors disabled` line appears in either log because the code path never attempts the fetch.

**Consequence:** The §2.4 funding-awareness design and the §3.1 funding-impact metric (≤0.5% P/L per position) were **not exercised and not measured** in this run. Funding impact is unknown, not zero. Any rerun that wants to validate funding behaviour needs either a working proxy egress path to `fapi.binance.com` or a documented alternate source.

---

## 13. Risk Events vs §4 / §5 Framework

### 13.1 §4 risk framework — no breaches

The framework was never stressed, because no position was ever held for more than 61 seconds and no losing trade occurred. Throttle (−3% DD → 0.15% risk) and halt (−5% DD → 24h pause) logic never armed. `halt_reason` and `halted_until` are empty in both `state.json` files.

| §4 control | Exercised? | Breach? |
|---|---|---|
| 0.30%/trade risk ($30 on $10K) | Yes | No |
| 0.15% weekend risk | Yes (both windows include weekends) | No |
| ≤3 open positions | Yes (max observed: 2 concurrent) | No |
| Hard SL on every entry | Yes | No |
| No SL widening | Yes | No |
| Throttle / halt ladders | **No — never armed** | n/a |

### 13.2 §5 kill criteria — none fired, but two are moot

| Kill condition | Fired? | Note |
|---|---|---|
| Account DD >12% | No | 0.00% observed (invalid) |
| Single-strategy DD >8% | No | 0.00% observed (invalid) |
| Feed outage >2h | **No — but not demonstrated** | Feed was healthy while polling; run ended by signal, not outage |
| Signal error rate >10% | No | No signal errors logged |
| API/key failure >4h | No | Feed healthy |
| Cumulative funding >2% | **Moot** | Funding never fetched (§12) |

### 13.3 Operational risk events (outside §4/§5)

| # | Event | Severity | Status |
|---|---|---|---|
| R1 | Run 1 SIGKILLed by openclaw cgroup on service restart | High | **Fixed** — systemd system unit for run 2 |
| R2 | Run 2 SIGTERMed after 47.9h, cause unrecorded | **High** | **Open — unexplained** |
| R3 | `crypto_factors_raw = 0.0` on all trades; funding model untested | Medium | **Open** — proxy egress blocked |
| R4 | `dual_tf_squeeze_pro` and `srmr_plus` never signalled | Medium | **Open — undiagnosed** |
| R5 | Fill model yields 100% TP1 at exactly 1.5R / 61s holds | **Critical** | **Open — invalidates all results** |
| R6 | 7-day AC not met: 2.8% and 28.5% of required duration | High | **Open** |

---

## 14. Recommendation: Strategies to Advance to Live Paper

### **ADVANCE NONE. Do not promote any strategy to live paper.**

Against the §6 post-run advancement criteria:

| Gate | Observed | Required | Verdict |
|---|---|---|---|
| Profit factor ≥1.3 | undefined (zero losses) | ≥1.3 | **Cannot evaluate** |
| Max drawdown ≤8% | 0.00% | ≤8% | Passes **vacuously** — never risked |
| Win rate ≥40% | 100% | ≥40% | Passes **vacuously** — defect artifact |
| Sharpe ≥1.0 | 10.0 | ≥1.0 | Passes **vacuously** — degenerate distribution |
| Avg R ≥0.3R | 1.50R | ≥0.3R | Passes **vacuously** — constant by construction |

Every apparent pass is vacuous: each metric is an artifact of a fill model that never produced a loss. There is no evidence base on which to advance, retune, or archive any strategy.

**Recommendation ladder applied to this result: neither "advance" nor "archive."** Archiving requires a valid negative result; a broken harness is not one. The correct disposition is **invalidate and re-run after repair.**

### 14.1 Preconditions before any rerun

1. **Fix the fill model (R5).** Add a bar-index integrity assertion that fails the run if any exit is evaluated against a bar closing after the decision timestamp. Prove the fix on a replay over the Oct 7–8 window: the rerun must reproduce a *mixed* outcome distribution (some losses, some TP2/TP3, some still-open trades, varied hold times). A rerun that again returns 100% wins at exactly 1.5R means the fix failed.
2. **Root-cause R2.** Determine what sent SIGTERM at 2026-10-09T00:11:13Z. A 7-day run cannot be scheduled without knowing why the last one stopped at 47.9h.
3. **Restore OI/funding (R3)** or formally descope the funding-aware design in §2.4 and the funding metric in §3.1 from the validation claim.
4. **Diagnose R4.** Confirm whether `dual_tf_squeeze_pro` and `srmr_plus` can signal at all on 1h bars. If they cannot, the 3-strategy comparison in §3.2 is not achievable under the current 1h constraint and the baseline needs rescoping (M15 entry + H1 context is specified in §2 but blocked by CRYPTO-A2).
5. **Re-baseline the duration.** 24 trades in 2.9 days is too thin for any of the §3.1 thresholds. Even with a correct harness, 7 days on 1h bars yields ~40–60 trades total across 3 pairs — enough for a directional read, not for a Sharpe gate. Consider extending to 21–30 days, or accept that Sharpe/Sortino gates are unreachable at this sample size and demote them to "track only."

### 14.2 Explicitly not recommended

- Do not advance `donchian_atr_trend_v2` on the strength of a 100% win rate. That rate is a bug report.
- Do not treat the +$83.74 combined P&L as a validated result. It is the arithmetic output of a defective fill path.
- Do not archive any strategy. No valid measurement exists to support discarding one.

---

## 15. Artifacts & Reproducibility

| Artifact | Path |
|---|---|
| Run 1 state | `data/crypto/paper_run_2026-10-04/state.json` (3 trades, equity $10,008.98) |
| Run 1 trades | `data/crypto/paper_run_2026-10-04/trades.jsonl` (3 lines) |
| Run 1 log | `data/crypto/paper_run_2026-10-04/logs/status.log` (identical to `nohup.out`) |
| Run 2 state | `data/crypto/paper_run_2026-10-07/state.json` (21 trades, equity $10,074.76) |
| Run 2 trades | `data/crypto/paper_run_2026-10-07/trades.jsonl` (21 lines) |
| Run 2 log | `data/crypto/paper_run_2026-10-07/logs/status.log` (identical to `stdout.log`) |
| Harness | `scripts/crypto_paper_trading_7day.py` (960L, mtime 2026-10-04T20:14:42Z) |
| Unit file | `/etc/systemd/system/crypto-paper-7day-rerun.service` |

Reproduction: read `trades.jsonl` from either directory and assert `len({round(t["r_multiple"],3) for t in trades}) == 1` and `len({t["exit_reason"] for t in trades}) == 1`. Both assertions hold for all 24 trades across both runs. That single check is sufficient to demonstrate the defect without rerunning anything.

## 16. Acceptance Criteria Status

| AC | Status |
|---|---|
| 7-day paper trading run completed | ❌ **NOT MET** — 4.74h and 47.9h vs 168h required |
| Report covers win rate / DD / Sharpe per strategy × pair | ✅ Met (§11) — but metrics are invalid per §10 |
| Recommendation on which strategies advance to live paper | ✅ Met (§14) — advance none |
| Risk events documented | ✅ Met (§13) — 6 events, 5 open |

**AC1 unmet and unmeetable without a harness repair and a full rerun. This card cannot close as done.**

---

*Report generated 2026-10-11 by Ava. Figures in §11 are reproduced as-recorded from run artifacts; §10 documents why they carry no predictive information.*
