# stop-width probe report — XAUUSD IS

schema `stop-width-probe-v1`; target 1.5R via the loop's own `apply_loop_target`; burnt=False.

## M15 — stop rule a: clamp(1.5 * ATR14, 10, 30) pips (strategy's own emitted stop)

| cell | n | hit rate | BE hit rate | expectancy R | PF | time-stop | trades/mo | verdict |
|---|---|---|---|---|---|---|---|---|
| baseline-long|a|M15 | 371 | 0.2318 | 0.4000 | -0.4178 | 0.4542 | 0.0000 | 19.7764 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) |
| baseline-short|a|M15 | 371 | 0.2561 | 0.4000 | -0.3571 | 0.5182 | 0.0000 | 19.7764 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) |
| kz-adx|a|M15 | 19 | 0.1053 | 0.4000 | -0.7368 | 0.1765 | 0.0000 | 1.0128 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) |

Family minus pooled baseline:

| family | d n | d hit rate | d expectancy R | d PF | d trades/mo |
|---|---|---|---|---|---|
| kz-adx|a|M15 | -723 | -0.1387 | -0.3494 | — | -38.5400 |
