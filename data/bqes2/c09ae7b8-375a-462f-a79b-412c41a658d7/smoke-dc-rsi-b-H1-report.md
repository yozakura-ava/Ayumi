# stop-width probe report — XAUUSD IS

schema `stop-width-probe-v1`; target 1.5R via the loop's own `apply_loop_target`; burnt=False; cost model: Liora FTMO table via tournament.harness.cost_model_for('XAUUSD') (net columns are NET of costs; gross columns are before costs).

## H1 — stop rule b: 1 x ATR14, uncapped (the ATR14 the strategy itself used)

span: 2024-09-06T00:00:00+00:00 .. 2026-03-30T23:00:00+00:00 — 9098 bars used, 18.76 months covered.

| cell | n | hit rate net | hit rate gross | BE hit rate gross | BE hit rate net | exp R gross | exp R net | PF gross | PF net | Wilson 95% CI (hit rate net) | time-stop share gross | trades/mo net | verdict | readability |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-long|b|H1 | 9069 | 0.4391 | 0.4392 | 0.4000 | 0.4160 | 0.0977 | 0.0576 | 1.1743 | 1.0989 | [0.4289, 0.4493] | 0.0000 | 483.4638 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| baseline-short|b|H1 | 9069 | 0.3640 | 0.3640 | 0.4000 | 0.4160 | -0.0898 | -0.1298 | 0.8587 | 0.8037 | [0.3541, 0.3739] | 0.0000 | 483.4638 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| dc-rsi|b|H1 | 914 | 0.4376 | 0.4376 | 0.4000 | 0.4162 | 0.0941 | 0.0535 | 1.1673 | 1.0913 | [0.4058, 0.4700] | 0.0000 | 48.7249 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| dc-rsi|long|b|H1 | 643 | 0.4743 | 0.4743 | 0.4000 | 0.4171 | 0.1858 | 0.1430 | 1.3536 | 1.2605 | [0.4360, 0.5130] | 0.0000 | 34.2780 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| dc-rsi|short|b|H1 | 271 | 0.3506 | 0.3506 | 0.4000 | 0.4141 | -0.1236 | -0.1590 | 0.8097 | 0.7637 | [0.2962, 0.4091] | 0.0000 | 14.4469 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |

Family minus pooled baseline:

| family | d n | d hit rate | d expectancy R | d PF | d trades/mo |
|---|---|---|---|---|---|
| dc-rsi|b|H1 | -17224 | +0.0361 | +0.0896 | — | -918.2027 |

Family minus DIRECTION-MATCHED (same-side) baseline:

Each family side is compared with the population cell of the SAME side (baseline-long / baseline-short); the pooled delta above is kept for continuity.

| family | side | n | hit rate net | hit rate gross | Wilson 95% CI (hit rate net) | BE hit rate net | d hit rate net (same-side) | d expectancy R net (same-side) | baseline cell | readability |
|---|---|---|---|---|---|---|---|---|---|---|
| dc-rsi|b|H1 | long | 643 | 0.4743 | 0.4743 | [0.4360, 0.5130] | 0.4171 | +0.0353 | +0.0854 | baseline-long|b|H1 | ok |
| dc-rsi|b|H1 | short | 271 | 0.3506 | 0.3506 | [0.2962, 0.4091] | 0.4141 | -0.0134 | -0.0291 | baseline-short|b|H1 | ok |
