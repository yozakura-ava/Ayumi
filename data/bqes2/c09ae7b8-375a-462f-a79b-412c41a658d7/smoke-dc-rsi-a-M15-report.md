# stop-width probe report — XAUUSD IS

schema `stop-width-probe-v1`; target 1.5R via the loop's own `apply_loop_target`; burnt=False; cost model: Liora FTMO table via tournament.harness.cost_model_for('XAUUSD') (net columns are NET of costs; gross columns are before costs).

## M15 — stop rule a: clamp(1.5 * ATR14, 10, 30) pips (strategy's own emitted stop)

span: 2024-09-06T02:00:00+00:00 .. 2026-03-30T23:45:00+00:00 — 36350 bars used, 18.76 months covered.

| cell | n | hit rate net | hit rate gross | BE hit rate gross | BE hit rate net | exp R gross | exp R net | PF gross | PF net | Wilson 95% CI (hit rate net) | time-stop share gross | trades/mo net | verdict | readability |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-long|a|M15 | 36321 | 0.3856 | 0.3856 | 0.4000 | 0.4505 | -0.0359 | -0.1622 | 0.9416 | 0.7656 | [0.3807, 0.3907] | 0.0000 | 1936.4308 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| baseline-short|a|M15 | 36321 | 0.3577 | 0.3577 | 0.4000 | 0.4505 | -0.1058 | -0.2321 | 0.8353 | 0.6792 | [0.3528, 0.3626] | 0.0000 | 1936.4308 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| dc-rsi|a|M15 | 3476 | 0.3723 | 0.3723 | 0.4000 | 0.4505 | -0.0693 | -0.1956 | 0.8896 | 0.7234 | [0.3563, 0.3885] | 0.0000 | 185.3207 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| dc-rsi|long|a|M15 | 2228 | 0.3990 | 0.3990 | 0.4000 | 0.4506 | -0.0025 | -0.1290 | 0.9959 | 0.8095 | [0.3789, 0.4195] | 0.0000 | 118.7844 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| dc-rsi|short|a|M15 | 1248 | 0.3245 | 0.3245 | 0.4000 | 0.4503 | -0.1887 | -0.3145 | 0.7206 | 0.5865 | [0.2991, 0.3510] | 0.0000 | 66.5363 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |

Family minus pooled baseline:

| family | d n | d hit rate | d expectancy R | d PF | d trades/mo |
|---|---|---|---|---|---|
| dc-rsi|a|M15 | -69166 | +0.0006 | +0.0015 | — | -3687.5409 |

Family minus DIRECTION-MATCHED (same-side) baseline:

Each family side is compared with the population cell of the SAME side (baseline-long / baseline-short); the pooled delta above is kept for continuity.

| family | side | n | hit rate net | hit rate gross | Wilson 95% CI (hit rate net) | BE hit rate net | d hit rate net (same-side) | d expectancy R net (same-side) | baseline cell | readability |
|---|---|---|---|---|---|---|---|---|---|---|
| dc-rsi|a|M15 | long | 2228 | 0.3990 | 0.3990 | [0.3789, 0.4195] | 0.4506 | +0.0134 | +0.0332 | baseline-long|a|M15 | ok |
| dc-rsi|a|M15 | short | 1248 | 0.3245 | 0.3245 | [0.2991, 0.3510] | 0.4503 | -0.0332 | -0.0824 | baseline-short|a|M15 | ok |
