# stop-width probe report — XAUUSD IS

schema `stop-width-probe-v1`; target 1.5R via the loop's own `apply_loop_target`; burnt=False; cost model: Liora FTMO table via tournament.harness.cost_model_for('XAUUSD') (net columns are NET of costs; gross columns are before costs).

## M15 — stop rule a: clamp(1.5 * ATR14, 10, 30) pips (strategy's own emitted stop)

span: 2024-09-06T02:00:00+00:00 .. 2026-03-30T23:45:00+00:00 — 36350 bars used, 18.76 months covered.

| cell | n | hit rate net | hit rate gross | BE hit rate gross | BE hit rate net | exp R gross | exp R net | PF gross | PF net | Wilson 95% CI (hit rate net) | time-stop share gross | trades/mo net | verdict | readability |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-long|a|M15 | 36321 | 0.3856 | 0.3856 | 0.4000 | 0.4505 | -0.0359 | -0.1622 | 0.9416 | 0.7656 | [0.3807, 0.3907] | 0.0000 | 1936.4308 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| baseline-short|a|M15 | 36321 | 0.3577 | 0.3577 | 0.4000 | 0.4505 | -0.1058 | -0.2321 | 0.8353 | 0.6792 | [0.3528, 0.3626] | 0.0000 | 1936.4308 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| session-london-bo|a|M15 | 2296 | 0.3175 | 0.3175 | 0.4000 | 0.4500 | -0.2062 | -0.3313 | 0.6978 | 0.5686 | [0.2988, 0.3368] | 0.0000 | 122.4098 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| session-london-bo|long|a|M15 | 1290 | 0.3287 | 0.3287 | 0.4000 | 0.4500 | -0.1783 | -0.3033 | 0.7344 | 0.5984 | [0.3036, 0.3548] | 0.0000 | 68.7755 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| session-london-bo|short|a|M15 | 1006 | 0.3032 | 0.3032 | 0.4000 | 0.4500 | -0.2420 | -0.3670 | 0.6526 | 0.5318 | [0.2756, 0.3323] | 0.0000 | 53.6342 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |

Family minus pooled baseline:

| family | d n | d hit rate | d expectancy R | d PF | d trades/mo |
|---|---|---|---|---|---|
| session-london-bo|a|M15 | -70346 | -0.0541 | -0.1341 | — | -3750.4518 |

Family minus DIRECTION-MATCHED (same-side) baseline:

Each family side is compared with the population cell of the SAME side (baseline-long / baseline-short); the pooled delta above is kept for continuity.

| family | side | n | hit rate net | hit rate gross | Wilson 95% CI (hit rate net) | BE hit rate net | d hit rate net (same-side) | d expectancy R net (same-side) | baseline cell | readability |
|---|---|---|---|---|---|---|---|---|---|---|
| session-london-bo|a|M15 | long | 1290 | 0.3287 | 0.3287 | [0.3036, 0.3548] | 0.4500 | -0.0570 | -0.1412 | baseline-long|a|M15 | ok |
| session-london-bo|a|M15 | short | 1006 | 0.3032 | 0.3032 | [0.2756, 0.3323] | 0.4500 | -0.0545 | -0.1349 | baseline-short|a|M15 | ok |
