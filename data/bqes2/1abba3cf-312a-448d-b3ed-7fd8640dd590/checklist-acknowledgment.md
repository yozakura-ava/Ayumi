# card 1abba3cf — pre-build checklist acknowledgment (builder: tsubaki)

Checklist /home/ava-agent/.openclaw/workspace/data/build-checklists/1abba3cf-312a-448d-b3ed-7fd8640dd590.json read in full before building; card notes read in full; base 7e87269b confirmed clean on reina/stop-width-probe-g1.

- AC8/AC9 checked FIRST: strategies_v2 emit only the clamped stop, but the raw ATR14 IS recoverable — MarketState.atr (src/forex_bot/backtest/types.py) is a pure property of the trailing 15-bar window and is exactly the value strategies_v2._signal reads as state.atr. Probe recovers it via atr14_at(); no stop-and-report needed. Verified byte-equivalence by test_atr14_at_matches_market_state.
- Frozen files: scripts/rsi_cycle_runner_stageb.py, scripts/rsi_v2/emission.py — untouched (verified via git diff before/after every milestone).
- Exactly two new files built (an intermediate core-module draft was folded back into the driver after I noticed it violated allowed_files).
- Target: stageb.apply_loop_target only; driver never multiplies by tp_r (pinned by spy test).
- Window guard refuses non-IS before load_bars; burnt label; bar_windows first/last recorded (AC4).
- Scoped tests only via run_test_scope.sh; no full suite; no OOM events; no data-folder deletions (probe only WRITES under data/rsi/spot-checks/).
- Commit bodies carry DELEG-REF: aa416d80-8099-4037-a474-2e81f605f895.
- pip conventions: XAUUSD pip = 0.1 (PIP_SIZES); stop (a) baseline replicates strategies_v2._signal clamp math; stop (b) = ATR14 price, uncapped, one rule for family and baseline.
