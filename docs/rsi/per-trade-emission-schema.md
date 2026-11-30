"""Schema doc — per-trade JSONL emission beside the per-cycle review JSON.

Card 1b852817 Part A.  The Stage-B cycle runner
(``scripts/rsi_cycle_runner_stageb.py``) writes one JSONL row per simulated
trade to ``data/rsi/cycle-NNN-trades.jsonl`` (sibling of
``data/rsi/cycle-NNN-review.json``, default ``--out`` naming).  Disable with
``--no-trade-emission``.  Rows are produced by
``scripts/rsi_v2/per_trade_emission.py`` from the bars/signals/trades/cost
model each cell already computed — emission is ADDITIVE; a pinned test
(``tests/unit/rsi_v2/test_per_trade_emission.py``) proves per-cell aggregates
are identical with emission on vs off.

## Row schema — ``ayumi-per-trade-row-v1``

Identity / context
- ``schema``: literal ``ayumi-per-trade-row-v1``.
- ``cell_id``: ``<strategy_id>@<window>`` — same key the review JSON uses.
- ``family``: strategy family (``strategy_id.split("/")[0]``).
- ``symbol``, ``timeframe``: cell context (currently XAUUSD / M15).
- ``window``: ``IS`` or ``OOS``.  ``is_oos``: ``"IS"``/``"OOS"`` flag.
- ``code_commit``: short SHA of the tree that produced the rows
  (``unknown`` outside a git tree).

Trade record
- ``entry_ts``: UTC ISO timestamp of the entry bar (filled at that bar's
  CLOSE — harness convention; see ``entry_fill_note``).
- ``exit_ts``: UTC ISO timestamp of the exit bar.
- ``direction``: ``long`` / ``short``.
- ``entry``, ``sl``, ``tp``, ``exit``: price levels (9 dp).  ``exit`` is the
  price the simulated exit model booked (SL price on ``sl``/``sl_first``;
  TP price on ``tp``; exit-bar OPEN on ``max_hold``; last-bar CLOSE on
  ``eod`` — the harness force-close); ``null`` for an unknown
  future exit reason — never guessed.
- ``exit_reason``: ``tp`` | ``sl`` | ``sl_first`` (same-bar worst case) |
  ``max_hold`` | ``eod``.
- ``bars_held``: bars from entry bar (inclusive) to exit bar (inclusive) − 1,
  exactly as ``tournament.harness._simulate_trades`` books it.

R units (1R = |entry − sl| in price terms)
- ``realised_r``: NET realised outcome R (``pnl_fraction / risk_per_trade``).
- ``realised_r_gross``: pre-cost realised R.
- ``mfe_r``: TRUE maximum favourable excursion in R (bar extremes over the
  trade's life, exit-bar-inclusive — upper bound when the exit was intrabar;
  identical convention to the review's ``expected_move_r``).
- ``mae_r``: TRUE maximum adverse excursion in R (mirror convention of
  ``mfe_r``).

Cost model fields (per-trade, as booked by the cell)
- ``cost_fraction``: round-turn cost as a fraction of equity.
- ``cost_modeled``: false means UNMODELED (no cost model for the symbol) —
  not free.

## pip_dependent flags (card AC4)

R-based outputs are traced to two code paths:

1. ``tournament/harness.py`` ``_close_at``: gross R =
   ``(exit − entry) × dir / |entry − sl|`` — a dimensionless PRICE-DISTANCE
   ratio.  **Independent of pip value.**  Same for ``mfe_r`` / ``mae_r``
   (``scripts/rsi_cycle_runner_stageb.py:_mfe_r`` and its MAE mirror) and all
   price levels / timestamps / ``bars_held``.
2. ``tournament/harness.py`` ``_cost_fraction_for_trade``:
   ``qty_lots = (r_fraction × equity) / (sl_distance_pips ×
   pip_value_per_lot)`` and cost in pips × lots.  **Depends on pip_size and
   pip_value_per_lot** — the PR #15 bug class.  The NET ``realised_r``
   subtracts this cost, so it inherits the dependency.

``row.pip_dependent_fields`` lists the flags in the row itself:

| field           | pip_dependent | why |
|-----------------|---------------|-----|
| realised_r      | true          | net of cost whose sizing uses pip_value_per_lot |
| cost_fraction_r | true          | pips-denominated sizing |
| lots            | true          | risk / (sl_pips × pip_value_per_lot) |
| realised_r_gross| false         | pure price-distance ratio |
| mfe_r, mae_r    | false         | bar-extreme price-distance ratios |
| entry/sl/tp/exit| false         | price levels |
| bars_held, *_ts | false         | bar indices / timestamps |

(Note: ``cost_fraction`` is emitted in equity-fraction units;
``cost_fraction_r`` in the flag list refers to its R-unit equivalent
``cost_fraction / risk_per_trade`` when consumed downstream.)

## Feature block (``features`` object, computed at the entry bar)

Computed from bars already loaded (cheap, no extra data pass):

- ``asia_range_width_atr``: prior Asia-session range width (high − low of the
  core Asia window found by ``AsiaSessionAnalyzer.analyze_asia_range``,
  ``signal_engine/pattern_detector.py``) divided by ATR(14) at entry.
- ``asia_is_tradable``, ``asia_is_consolidated``: the analyzer's own flags.
- ``bandwidth_pct``: Bollinger bandwidth at entry (20, 2.0).
- ``bandwidth_percentile_200``: percentile of that value in the trailing
  ≤200-bar bandwidth history; ``squeeze_state``: ``squeeze`` when ≤ 25th
  percentile, else ``expansion``.
- ``mfi_14``, ``mfi_state``: MFI value; ``overbought`` ≥ 80, ``oversold`` ≤ 20,
  else ``neutral``.
- ``killzone_flag``: 1 when the entry bar is in LONDON / NY_AM / NY_PM
  (``backtest.types.determine_session``), else 0.

Not computed by these cycle families — ALWAYS ``null`` with a
``<field>_reason`` string, never fabricated (card AC2):

- ``entry_confidence`` / ``confluence_score``: only the TTS-era strategy path
  builds a ``ConfluenceScorer`` candidate.
- ``regime_label``: ``RegimeDetector`` is not invoked on the walk-forward
  path (needs HTF frames).
- ``htf_alignment_score``: the path loads a single M15 frame only.

Every ``null`` feature carries a sibling ``<field>_reason``.
"""
