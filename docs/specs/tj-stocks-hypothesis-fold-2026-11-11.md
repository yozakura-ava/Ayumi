# TJ Stocks Hypothesis Fold — 2026-11-11

> Source: `data/research/tj-stocks/hypothesis-pack.md` (ava workspace; 370 posts,
> Dec 2024 → Nov 2026, 210 strategies / 129 screens / 117 regime gauges / 132 hypotheses).
> Status: research INPUT only. Nothing here is validated; every item entering the RSI
> loop must pass the ratified Cabal bar (point-in-time data, tournament scorecard).
> Split per Owner directive 2026-11-11: some items are portfolio-investing material;
> others are candidate futures-loop proposals.

## A. Futures / RSI-loop candidates (Ayumi-relevant)

| # | Theme (from pack) | Futures translation | Proposed loop entry |
|---|---|---|---|
| A1 | Market-regime filter for long/short exposure (VIX proxy, trend filter, 200-period gate) | Regime gate on index futures (e.g., US500/NAS100): trade breakout entries only when instrument above its 200-period MA and ATR-expansion regime active | New gate-generator candidate (G-series); backtest: gate on/off PF comparison, M15+H1 |
| A2 | Momentum breakout with volume confirmation | Breakout entry on N-period high with volume/tick-activity confirmation; enter next-bar open; hold 20/60-bar horizons | Strategy-candidate spec; IS/OOS disjoint windows per Stage-B methodology |
| A3 | Asymmetric add-to-winners (no averaging down) | Pyramiding rule: add only to positions at floating profit, cut at initial-stop breach; never add to losers | Exit-management proposal; pairs against flat-size baseline. **APPROVED (Owner, option 1, 2026-11-11):** adds capped ≤2× base size; each add carries its own stop such that a full stack reversal stays within ~50% of the FTMO daily loss limit. Cleared for spec.
| A4 | Blow-off top / euphoria exhaustion exits | Exhaustion-exit overlay: parabolic slope + range-expansion climax detection triggers profit-taking rather than reversal entry | Exit overlay spec; test on XAUUSD + index futures |
| A5 | Headlines ≠ exits / trend persistence | Shock-persistence rule: discretionary-news days do NOT force exits if trend structure intact (higher lows intact) | Behavior rule for live ops; backtestable as "hold through gap-revert days". **RULED (Owner, 2026-11-11):** FTMO/futures = option 2 (hold on structure, but hard daily-DD valve exits regardless of structure); portfolio lane = option 1 (pure structural hold, no valve) since prop-firm limits don't apply. |
| A6 | Longer holding horizon reduces signal noise | Holding-period sweep: compare 1×/4×/16× base horizon on same signals; friction-adjusted | Methodology check inside existing test harness (cheap) |

## B. Portfolio-investing material (NOT futures loop; park for Owner's portfolio mgmt)

- B1 Screener-rank selection (top-2 of ranked universe) — equity portfolio rotation.
- B2 Relative-strength asset allocation / rotation across equities, commodities, crypto trend-following.
- B3 Fundamental+technical multi-factor ranking (earnings trajectory + chart structure).
- B4 Breadth / sector-leadership confirmation for index exposure.
- B5 Winner-add/loss-cut portfolio position management (same math as A3, portfolio sizing).
- B6 Event-driven macro cross-asset signals (commodity breakouts, single-stock catalysts).

## Disposition

- A1, A2, A4, A6 → next Stage-B cycle candidate queue (priority order: A1 gate first —
  cheapest to test, largest expected PF impact on existing strategies).
- A3, A5 → exit/ops rules; need Owner ruling on pyramiding vs FTMO constraints before spec.
- B1–B6 → portfolio lane; do NOT route through futures tournament scorecard.
