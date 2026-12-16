# Smoke probe — card c09ae7b8-375a-462f-a79b-412c41a658d7

Direction-matched probe: every family cell split into a long half and a short
half, each side compared with the population cell of the SAME side
(`baseline-long` / `baseline-short`); the pooled baseline delta is kept
alongside it.

## Exact commands (run from the worktree)

```
cd /home/ava-agent/projects/Ayumi/wt/c09ae7b8-probe
D=data/bqes2/c09ae7b8-375a-462f-a79b-412c41a658d7

# (1) THE SMOKE PROBE — one family, one stop rule, M15, FULL window, costed
/home/ava-agent/projects/Ayumi/.venv/bin/python scripts/rsi_v2/stop_width_probe.py \
  --families dc-rsi --stop-rules a --timeframes M15 --window IS \
  --out $D/smoke-dc-rsi-a-M15.json \
  --report $D/smoke-dc-rsi-a-M15-report.md

# (2) the second pinned break-even value (H1, rule b)
/home/ava-agent/projects/Ayumi/.venv/bin/python scripts/rsi_v2/stop_width_probe.py \
  --families dc-rsi --stop-rules b --timeframes H1 --window IS \
  --out $D/smoke-dc-rsi-b-H1.json \
  --report $D/smoke-dc-rsi-b-H1-report.md

# (3) wave-6 evaluability sweep (all eight new slugs, H1, full window)
/home/ava-agent/projects/Ayumi/.venv/bin/python scripts/rsi_v2/stop_width_probe.py \
  --families tf-donchian-h1,session-london-bo,mom-roc-ma,pullback-htf,mr-quiet-h1,session-ny-fade,bo-atr-confirm,mr-prev-day-range \
  --stop-rules a --timeframes H1 --window IS \
  --out $D/wave6-evaluability-H1-a.json \
  --report $D/wave6-evaluability-H1-a-report.md

# (4) the one M15-only wave-6 family, on its own timeframe
/home/ava-agent/projects/Ayumi/.venv/bin/python scripts/rsi_v2/stop_width_probe.py \
  --families session-london-bo --stop-rules a --timeframes M15 --window IS \
  --out $D/wave6-session-london-bo-M15-a.json \
  --report $D/wave6-session-london-bo-M15-a-report.md
```

No `--max-bars`: every run above is the FULL window (`truncated: false` in
each artifact). Every cell is costed (`cost_modeled: true`; the loop's own
`tournament.harness.cost_model_for('XAUUSD')` model).

## (1) The smoke probe — dc-rsi, stop rule a, M15, IS window

* artifact: `data/bqes2/c09ae7b8-375a-462f-a79b-412c41a658d7/smoke-dc-rsi-a-M15.json`
* report: `data/bqes2/c09ae7b8-375a-462f-a79b-412c41a658d7/smoke-dc-rsi-a-M15-report.md`
* span: 2024-09-06T02:00:00Z .. 2026-03-30T23:45:00Z, 36 350 bars, 18.76 months, `inside_window: true`, `coverage_ok: true`
* wall clock 4 m 20 s, max RSS 285 MB, exit status 0

### Per-side cells and per-side hit rates with Wilson 95% CI

| cell | n | hit rate net | hit rate gross | Wilson 95% CI (hit rate net) | BE hit rate gross | BE hit rate net | exp R gross | exp R net |
|---|---|---|---|---|---|---|---|---|
| baseline-long\|a\|M15 | 36 321 | 0.385645 | 0.385645 | [0.380651, 0.390662] | 0.4000 | **0.450524** | -0.035861 | -0.162172 |
| baseline-short\|a\|M15 | 36 321 | 0.357672 | 0.357672 | [0.352758, 0.362616] | 0.4000 | **0.450524** | -0.105793 | -0.232104 |
| dc-rsi\|a\|M15 (pooled family cell) | 3 476 | 0.372267 | 0.372267 | [0.356346, 0.388470] | 0.4000 | **0.450503** | -0.069333 | -0.195589 |
| dc-rsi\|long\|a\|M15 | 2 228 | 0.399013 | 0.399013 | [0.378869, 0.419503] | 0.4000 | 0.450595 | -0.002469 | -0.128956 |
| dc-rsi\|short\|a\|M15 | 1 248 | 0.324519 | 0.324519 | [0.299116, 0.350999] | 0.4000 | 0.450338 | -0.188702 | -0.314547 |

### Long/short trade split

`dc-rsi|a|M15` -> long 2 228 trades, short 1 248 trades (2 228 + 1 248 = 3 476 = the family cell's own count).

### Direction-matched deltas vs the POOLED delta

| side | family hit rate net | same-side baseline cell | baseline hit rate net | d hit rate (SAME-SIDE, direction-matched) | d expectancy R (same-side) | pooled d hit rate (pooled baseline) |
|---|---|---|---|---|---|---|
| long | 0.399013 | baseline-long\|a\|M15 | 0.385645 | **+0.013368** | +0.033216 | +0.000609 |
| short | 0.324519 | baseline-short\|a\|M15 | 0.357672 | **-0.033153** | -0.082443 | (pooled d hit rate +0.000609) |

The pooled comparison flattens a family that is clearly LONG-positive
(+0.0134 vs its own long population cell) and clearly SHORT-negative
(-0.0332 vs its own short population cell) into +0.0006 — that is exactly
the misread this card removes.

### The two pinned break-even values

* **M15 rule a: `breakeven_hit_rate_net` = 0.4505** — reproduced: the
  `dc-rsi|a|M15` cell prints **0.450503** (drag = expectancy_r_gross -
  expectancy_r = 0.1262565; (1 + drag) / 2.5 = 0.4505026) and the M15 rule-a
  baseline cells print **0.450524**. Both round to the card's pinned 0.4505.
* **H1 rule b long: `breakeven_hit_rate_net` = 0.4160** — reproduced in run
  (2): `baseline-long|b|H1` prints **0.416022** (drag 0.0400550) and the
  `dc-rsi|long|b|H1` cell prints 0.417131. The pinned 0.4160 is the H1
  rule-b long cell's value.

Both values are also pinned as unit tests
(`tests/rsi_v2/test_probe_direction_matched.py::TestBreakevenNet`).

## (2) H1 rule b (dc-rsi) — the second pinned value

* artifact: `data/bqes2/c09ae7b8-375a-462f-a79b-412c41a658d7/smoke-dc-rsi-b-H1.json`
* span 2024-09-06 .. 2026-03-30, 9 098 H1 bars, 18.76 months, `coverage_ok: true`
* `baseline-long|b|H1` n 9 069, hit rate net 0.439078, Wilson [0.428892, 0.449316], BE net 0.416022
* `baseline-short|b|H1` n 9 069, hit rate net 0.363987, Wilson [0.354144, 0.373945], BE net 0.416022
* `dc-rsi|b|H1` n 914, hit rate net 0.437637, Wilson [0.405802, 0.469993], split long 643 / short 271
* `dc-rsi|long|b|H1` n 643, hit rate net 0.474339, Wilson [0.436010, 0.512973], BE net 0.417131
* `dc-rsi|short|b|H1` n 271, hit rate net 0.350554, Wilson [0.296194, 0.409091], BE net 0.414145
* direction-matched: long d hit rate **+0.035261** vs baseline-long; short d hit rate **-0.013434** vs baseline-short
* pooled d hit rate +0.036104 (kept for continuity)

## (3) Wave-6 evaluability sweep — all eight new slugs, H1, rule a, full window

artifact: `data/bqes2/c09ae7b8-375a-462f-a79b-412c41a658d7/wave6-evaluability-H1-a.json`

| family | n trades (pooled) | long | short | d hit rate long (same-side) | d hit rate short (same-side) | note |
|---|---|---|---|---|---|---|
| tf-donchian-h1 | 726 | 557 | 169 | -0.026490 | -0.094622 | |
| session-london-bo | 0 | 0 | 0 | — | — | M15-only family (catalog_wave6 timeframes = M15); run (4) measures it on M15 |
| mom-roc-ma | 2 346 | 1 404 | 942 | -0.046484 | -0.070143 | |
| pullback-htf | 317 | 169 | 148 | -0.023473 | -0.073672 | |
| mr-quiet-h1 | 85 | 24 | 61 | -0.003749 | -0.011200 | too thin to read (n < 100) |
| session-ny-fade | 209 | 104 | 105 | -0.087082 | +0.043445 | |
| bo-atr-confirm | 471 | 265 | 206 | -0.031422 | -0.095714 | |
| mr-prev-day-range | 196 | 66 | 130 | -0.094658 | -0.036042 | long side too thin to read (n = 66) |

All eight wave-6 families construct, walk and score through the probe's own
plumbing — no wave-6 template was modified.

## (4) session-london-bo on its own timeframe (M15, rule a, full window)

artifact: `data/bqes2/c09ae7b8-375a-462f-a79b-412c41a658d7/wave6-session-london-bo-M15-a.json`

* pooled 2 296 trades; long 1 290 / short 1 006
* long hit rate net 0.328682, Wilson [0.303590, 0.354791], d hit rate **-0.056962** vs baseline-long
* short hit rate net 0.303181, Wilson [0.275571, 0.332288], d hit rate **-0.054491** vs baseline-short

## Named gaps

* **NONE for evaluability.** All eight wave-6 families are evaluable by the
  probe's plumbing on their catalog timeframes; no wave-6 class had to be
  excluded, and the anchor path was not touched to make that true.
* **Named gap (scope, not defect): `session-london-bo` emits zero signals on
  H1.** Its catalog row (`catalog_wave6.py`) declares `timeframes=("M15",)` —
  an M15-only family — so an H1 measurement of it is empty by construction
  (its H1 cells are recorded as "no trades on this side", not as a failure).
  Measured on M15 it produces 2 296 trades (run 4). The same holds in
  reverse for the two H1-only families (`tf-donchian-h1`, `mr-quiet-h1`)
  when measured on M15: the M15 measurement of those two is not part of this
  card's evidence.
* **Named gap (readability, reported not fixed):** cells with fewer than 100
  trades are marked "too thin to read" in the report and flagged
  `too_thin: true` in the artifact (`mr-quiet-h1` on H1: 85 trades; its long
  side 24; `mr-prev-day-range` long side 66). They are reported, not
  excluded — the threshold is a read-out convention, not a filter.
* The card's two pinned break-even values are reproduced by the live probe
  (0.4505 on M15 rule a, 0.4160 on the H1 rule-b long cell).

## Data-folder rule

Nothing under any `data/` folder was deleted, moved, renamed or cleaned in
any checkout. This folder was created and written into only
(`data/bqes2/c09ae7b8-375a-462f-a79b-412c41a658d7/`); every artifact above is
a NEW file name.
