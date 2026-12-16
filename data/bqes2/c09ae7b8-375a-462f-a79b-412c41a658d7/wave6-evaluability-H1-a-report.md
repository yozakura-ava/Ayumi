# stop-width probe report — XAUUSD IS

schema `stop-width-probe-v1`; target 1.5R via the loop's own `apply_loop_target`; burnt=False; cost model: Liora FTMO table via tournament.harness.cost_model_for('XAUUSD') (net columns are NET of costs; gross columns are before costs).

## H1 — stop rule a: clamp(1.5 * ATR14, 10, 30) pips (strategy's own emitted stop)

span: 2024-09-06T00:00:00+00:00 .. 2026-03-30T23:00:00+00:00 — 9098 bars used, 18.76 months covered.

| cell | n | hit rate net | hit rate gross | BE hit rate gross | BE hit rate net | exp R gross | exp R net | PF gross | PF net | Wilson 95% CI (hit rate net) | time-stop share gross | trades/mo net | verdict | readability |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-long|a|H1 | 9069 | 0.3371 | 0.3371 | 0.4000 | 0.4500 | -0.1572 | -0.2822 | 0.7629 | 0.6216 | [0.3274, 0.3469] | 0.0000 | 483.4638 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| baseline-short|a|H1 | 9069 | 0.2899 | 0.2899 | 0.4000 | 0.4500 | -0.2752 | -0.4002 | 0.6124 | 0.4990 | [0.2806, 0.2993] | 0.0000 | 483.4638 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| tf-donchian-h1|a|H1 | 726 | 0.2837 | 0.2837 | 0.4000 | 0.4500 | -0.2906 | -0.4156 | 0.5942 | 0.4842 | [0.2522, 0.3176] | 0.0000 | 38.7027 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| tf-donchian-h1|long|a|H1 | 557 | 0.3106 | 0.3106 | 0.4000 | 0.4500 | -0.2235 | -0.3485 | 0.6758 | 0.5506 | [0.2736, 0.3502] | 0.0000 | 29.6934 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| tf-donchian-h1|short|a|H1 | 169 | 0.1953 | 0.1953 | 0.4000 | 0.4500 | -0.5118 | -0.6368 | 0.3640 | 0.2966 | [0.1426, 0.2615] | 0.0000 | 9.0093 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| session-london-bo|a|H1 | 0 | — | — | 0.4000 | — | — | — | — | — | — | — | 0.0000 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | too thin to read (n < 100) |
| mom-roc-ma|a|H1 | 2346 | 0.2621 | 0.2621 | 0.4000 | 0.4500 | -0.3446 | -0.4696 | 0.5329 | 0.4342 | [0.2448, 0.2803] | 0.0000 | 125.0641 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| mom-roc-ma|long|a|H1 | 1404 | 0.2906 | 0.2906 | 0.4000 | 0.4500 | -0.2735 | -0.3985 | 0.6145 | 0.5007 | [0.2674, 0.3149] | 0.0000 | 74.8465 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| mom-roc-ma|short|a|H1 | 942 | 0.2197 | 0.2197 | 0.4000 | 0.4500 | -0.4506 | -0.5756 | 0.4224 | 0.3442 | [0.1945, 0.2473] | 0.0000 | 50.2175 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| pullback-htf|a|H1 | 317 | 0.2681 | 0.2681 | 0.4000 | 0.4500 | -0.3297 | -0.4547 | 0.5496 | 0.4478 | [0.2224, 0.3195] | 0.0000 | 16.8991 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| pullback-htf|long|a|H1 | 169 | 0.3136 | 0.3136 | 0.4000 | 0.4500 | -0.2160 | -0.3410 | 0.6853 | 0.5584 | [0.2485, 0.3870] | 0.0000 | 9.0093 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| pullback-htf|short|a|H1 | 148 | 0.2162 | 0.2162 | 0.4000 | 0.4500 | -0.4595 | -0.5845 | 0.4138 | 0.3372 | [0.1575, 0.2893] | 0.0000 | 7.8898 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| mr-quiet-h1|a|H1 | 85 | 0.2941 | 0.2941 | 0.4000 | 0.4500 | -0.2647 | -0.3897 | 0.6250 | 0.5093 | [0.2079, 0.3982] | 0.0000 | 4.5313 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | too thin to read (n < 100) |
| mr-quiet-h1|long|a|H1 | 24 | 0.3333 | 0.3333 | 0.4000 | 0.4500 | -0.1667 | -0.2917 | 0.7500 | 0.6111 | [0.1797, 0.5329] | 0.0000 | 1.2794 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | too thin to read (n < 100) |
| mr-quiet-h1|short|a|H1 | 61 | 0.2787 | 0.2787 | 0.4000 | 0.4500 | -0.3033 | -0.4283 | 0.5795 | 0.4722 | [0.1819, 0.4017] | 0.0000 | 3.2519 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | too thin to read (n < 100) |
| session-ny-fade|a|H1 | 209 | 0.2919 | 0.2919 | 0.4000 | 0.4500 | -0.2703 | -0.3953 | 0.6182 | 0.5038 | [0.2344, 0.3568] | 0.0000 | 11.1417 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| session-ny-fade|long|a|H1 | 104 | 0.2500 | 0.2500 | 0.4000 | 0.4500 | -0.3750 | -0.5000 | 0.5000 | 0.4074 | [0.1767, 0.3411] | 0.0000 | 5.5442 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| session-ny-fade|short|a|H1 | 105 | 0.3333 | 0.3333 | 0.4000 | 0.4500 | -0.1667 | -0.2917 | 0.7500 | 0.6111 | [0.2505, 0.4280] | 0.0000 | 5.5975 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| bo-atr-confirm|a|H1 | 471 | 0.2569 | 0.2569 | 0.4000 | 0.4500 | -0.3577 | -0.4827 | 0.5186 | 0.4225 | [0.2195, 0.2982] | 0.0000 | 25.1088 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| bo-atr-confirm|long|a|H1 | 265 | 0.3057 | 0.3057 | 0.4000 | 0.4500 | -0.2358 | -0.3608 | 0.6603 | 0.5380 | [0.2533, 0.3636] | 0.0000 | 14.1270 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| bo-atr-confirm|short|a|H1 | 206 | 0.1942 | 0.1942 | 0.4000 | 0.4500 | -0.5146 | -0.6396 | 0.3614 | 0.2945 | [0.1460, 0.2536] | 0.0000 | 10.9818 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| mr-prev-day-range|a|H1 | 196 | 0.2500 | 0.2500 | 0.4000 | 0.4500 | -0.3750 | -0.5000 | 0.5000 | 0.4074 | [0.1946, 0.3150] | 0.0000 | 10.4487 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |
| mr-prev-day-range|long|a|H1 | 66 | 0.2424 | 0.2424 | 0.4000 | 0.4500 | -0.3939 | -0.5189 | 0.4800 | 0.3911 | [0.1551, 0.3581] | 0.0000 | 3.5184 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | too thin to read (n < 100) |
| mr-prev-day-range|short|a|H1 | 130 | 0.2538 | 0.2538 | 0.4000 | 0.4500 | -0.3654 | -0.4904 | 0.5103 | 0.4158 | [0.1868, 0.3350] | 0.0000 | 6.9302 | clears the 1.5R floor geometry (tp_r=1.5, stop_rule=clamp(1.5 * ATR14, 10, 30) pips) | ok |

Family minus pooled baseline:

| family | d n | d hit rate | d expectancy R | d PF | d trades/mo |
|---|---|---|---|---|---|
| tf-donchian-h1|a|H1 | -17412 | -0.0297 | -0.0745 | — | -928.2249 |
| session-london-bo|a|H1 | -18138 | — | — | — | -966.9276 |
| mom-roc-ma|a|H1 | -15792 | -0.0513 | -0.1285 | — | -841.8635 |
| pullback-htf|a|H1 | -17821 | -0.0453 | -0.1135 | — | -950.0285 |
| mr-quiet-h1|a|H1 | -18053 | -0.0194 | -0.0485 | — | -962.3963 |
| session-ny-fade|a|H1 | -17929 | -0.0216 | -0.0542 | — | -955.7859 |
| bo-atr-confirm|a|H1 | -17667 | -0.0566 | -0.1416 | — | -941.8188 |
| mr-prev-day-range|a|H1 | -17942 | -0.0635 | -0.1588 | — | -956.4789 |

Family minus DIRECTION-MATCHED (same-side) baseline:

Each family side is compared with the population cell of the SAME side (baseline-long / baseline-short); the pooled delta above is kept for continuity.

| family | side | n | hit rate net | hit rate gross | Wilson 95% CI (hit rate net) | BE hit rate net | d hit rate net (same-side) | d expectancy R net (same-side) | baseline cell | readability |
|---|---|---|---|---|---|---|---|---|---|---|
| tf-donchian-h1|a|H1 | long | 557 | 0.3106 | 0.3106 | [0.2736, 0.3502] | 0.4500 | -0.0265 | -0.0663 | baseline-long|a|H1 | ok |
| tf-donchian-h1|a|H1 | short | 169 | 0.1953 | 0.1953 | [0.1426, 0.2615] | 0.4500 | -0.0946 | -0.2367 | baseline-short|a|H1 | ok |
| session-london-bo|a|H1 | long | — | — | — | — | — | — | — | baseline-long|a|H1 | no per-side split (the family emitted no trades on this side (one-sided family) — there is no hit rate to compare with the same-side baseline cell) |
| session-london-bo|a|H1 | short | — | — | — | — | — | — | — | baseline-short|a|H1 | no per-side split (the family emitted no trades on this side (one-sided family) — there is no hit rate to compare with the same-side baseline cell) |
| mom-roc-ma|a|H1 | long | 1404 | 0.2906 | 0.2906 | [0.2674, 0.3149] | 0.4500 | -0.0465 | -0.1163 | baseline-long|a|H1 | ok |
| mom-roc-ma|a|H1 | short | 942 | 0.2197 | 0.2197 | [0.1945, 0.2473] | 0.4500 | -0.0701 | -0.1755 | baseline-short|a|H1 | ok |
| pullback-htf|a|H1 | long | 169 | 0.3136 | 0.3136 | [0.2485, 0.3870] | 0.4500 | -0.0235 | -0.0588 | baseline-long|a|H1 | ok |
| pullback-htf|a|H1 | short | 148 | 0.2162 | 0.2162 | [0.1575, 0.2893] | 0.4500 | -0.0737 | -0.1843 | baseline-short|a|H1 | ok |
| mr-quiet-h1|a|H1 | long | 24 | 0.3333 | 0.3333 | [0.1797, 0.5329] | 0.4500 | -0.0037 | -0.0095 | baseline-long|a|H1 | too thin to read (n < 100) |
| mr-quiet-h1|a|H1 | short | 61 | 0.2787 | 0.2787 | [0.1819, 0.4017] | 0.4500 | -0.0112 | -0.0281 | baseline-short|a|H1 | too thin to read (n < 100) |
| session-ny-fade|a|H1 | long | 104 | 0.2500 | 0.2500 | [0.1767, 0.3411] | 0.4500 | -0.0871 | -0.2178 | baseline-long|a|H1 | ok |
| session-ny-fade|a|H1 | short | 105 | 0.3333 | 0.3333 | [0.2505, 0.4280] | 0.4500 | +0.0434 | +0.1085 | baseline-short|a|H1 | ok |
| bo-atr-confirm|a|H1 | long | 265 | 0.3057 | 0.3057 | [0.2533, 0.3636] | 0.4500 | -0.0314 | -0.0787 | baseline-long|a|H1 | ok |
| bo-atr-confirm|a|H1 | short | 206 | 0.1942 | 0.1942 | [0.1460, 0.2536] | 0.4500 | -0.0957 | -0.2394 | baseline-short|a|H1 | ok |
| mr-prev-day-range|a|H1 | long | 66 | 0.2424 | 0.2424 | [0.1551, 0.3581] | 0.4500 | -0.0947 | -0.2368 | baseline-long|a|H1 | too thin to read (n < 100) |
| mr-prev-day-range|a|H1 | short | 130 | 0.2538 | 0.2538 | [0.1868, 0.3350] | 0.4500 | -0.0360 | -0.0902 | baseline-short|a|H1 | ok |
