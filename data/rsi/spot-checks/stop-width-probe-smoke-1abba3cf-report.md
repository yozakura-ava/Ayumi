# stop-width probe report — XAUUSD IS

schema `stop-width-probe-v1`; target 1.5R via the loop's own `apply_loop_target`; burnt=False.

## M15 — stop rule b: 1 x ATR14, uncapped (the ATR14 the strategy itself used)

| cell | n | hit rate | BE hit rate | expectancy R | PF | time-stop | trades/mo | verdict |
|---|---|---|---|---|---|---|---|---|
| baseline-long|b|M15 | 3971 | 0.3772 | 0.4000 | -0.0569 | 0.9085 | 0.0000 | 211.6766 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) |
| baseline-short|b|M15 | 3971 | 0.4251 | 0.4000 | 0.0627 | 1.1091 | 0.0000 | 211.6766 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) |
| kz-adx|b|M15 | 181 | 0.3646 | 0.4000 | -0.0884 | 0.8609 | 0.0000 | 9.6483 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) |

Family minus pooled baseline:

| family | d n | d hit rate | d expectancy R | d PF | d trades/mo |
|---|---|---|---|---|---|
| kz-adx|b|M15 | -7761 | -0.0365 | -0.0913 | — | -413.7048 |
