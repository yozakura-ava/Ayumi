# Postmortem — card 0b27abc1: post-cutover eval-warmup false page + unprotected smoke position + SEV-1 wire-volume scale

**Sprint/incident:** 2026-11-20 (found 08:00Z by ava's morning beat, post-b761beaf-cutover)
**Card:** 0b27abc1-0e4b-4e79-9a68-389dd58e5683 (HIGH, incident-2026-11-20)
**Orchestrator:** reina · **Builder:** tsubaki (r1–r4) · **Reviewer:** rin (r1–r4)
**Merge:** services/ayumi-engine main `91daf889` (r1+r2) → `c09e1323` (r3+r4), branch build/0b27abc1-eval-warmup-closeposition
**Deploy:** broker restarted 09:23Z (r1+r2) and 10:24Z (r3+r4); roster restarted 10:26:10Z on final code

## BUILD-METADATA
- card_id: 0b27abc1-0e4b-4e79-9a68-389dd58e5683
- checklist: data/build-checklists/0b27abc1-0e4b-4e79-9a68-389dd58e5683-build.json (steps S1–S10 done; AC evidence recorded; checklist-stage retrospective: r1 spec under-covered live-wire semantics — r1's ops tool was DOA on real wire shapes (int/str position_id) and the volume-scale constant was inherited unverified from b761beaf; lesson: wire-format claims need live-probe evidence, not fixture-shaped tests)
- builder: tsubaki r1 (da2bb638, orchestrator-committed after budget-stall, attribution in commit) · r2 (e7df2286) · r3 (2a7c6469) · r4 (ac91da9c)
- review: rin r1 REWORK (1 BLOCKER/2 MEDIUM/1 LOW) → r2 APPROVE (0 MEDIUM+) → r3 REWORK (1 HIGH/2 LOW) → r4 APPROVE clear-for-merge (0 MEDIUM+, 2 non-blocking LOW: builder test-count misreport; default-lot warning message nit — follow-up)
- targeted_tests: HR5 only; final state 125+ green across touched files (rin independent reruns at r2: 125 incl. neighbors; r3: 122×2 + 314 sibling files; r4: 44+5 explicit green); 1 timing flake (broker-restart test) observed once under contention — passes isolated, rerun, and on clean main
- artifacts: data/build-reports-0b27abc1-targeted.txt (test evidence), data/build-reports-0b27abc1-ops.txt (live ops timeline + wire-volume ground truth)
- merge_sha: c09e1323 (services/ayumi-engine main; 7-commit local-ahead state vs origin unchanged per prior-card precedent)

## What was reported vs what was true

| Card claim (08:00Z beat) | Ground truth (journal + live probes) |
|---|---|
| "evals=0, eval trigger dead since 03:56Z" | Eval trigger correctly wired; broker-mode cold-start warmup had NOT yet elapsed. First evals fired 08:05:00Z (journal-verified, all 9 M5 strategies, eval #1/#2 progressing) |
| "past the 50 warmup ~05:15Z" | M5 arithmetic slip: 50×5min = 250min ⇒ 08:05Z (the beat snapshot was taken minutes before first eval) |
| "BUY 1 lot @ 1.09761" | The 1 lot was itself a relay artifact: smoke intended 0.01 lots, wire scale inflated ×100, TRUE fill = 1.0 lot EURUSD |
| tp=109990.0 "relay-scale artifact" | Confirmed: positions relay divides entry price by 10^5 but not tp/sl (relay bug, unfixed — follow-up) |

## Root causes (3, in discovery order)

1. **Eval-warmup invisibility (the page trigger).** Broker transport skips `_preload_historical_bars` (isinstance OpenApiSpotFeed gate) ⇒ cold-start warmup; `min_bars_for_evaluation=50` on M5 = 4h10m; zero INFO visibility of warmup progress; S1 Health `last=` counts from process start. Fix: per-completed-bar `[S1 Warmup]` INFO (flag consumed, byte-identical above threshold), `warmup=N/M` suffix on S1 Health (grep format preserved), heartbeat `strategy_evals_total` + `strategies_in_warmup`.
2. **Close-position surface gap.** IPC `send-order action=close` existed (CB2) but production `cTraderSession` lacked `close_position` (loud fall-through), and duck close defaulted `volume_lots=0.01` (silent partial-close trap). Fixed in r1/r2: `SessionOrderApi.close_position` (ProtoOAClosePositionReq, positionId-correlated), session delegation, explicit-volume requirement at duck+owner gates, ops `scripts/close_broker_position.py` (broker IPC only).
3. **SEV-1: 100× wire-volume inflation (found during ops, contained 09:28Z).** b761beaf r3's "cents-of-units lots×10^7" ruling is 100× wrong; cTrader FX wire = lots × 10^5 units. Evidence: 3 live fills (0.01→1.0 lot EURUSD; 0.74→74 lots USDJPY ×2 at 09:25Z, exposed by the first post-cutover strategy evals), account_state relay (/10^5), balance arithmetic. Fixed r3+r4: per-symbol `lotSize` from ProtoOASymbolsListRes as the wire authority (name+symbolId keyed, fail-closed on unresolved), close = ONE ReconcileReq + Decimal full-close guard + cold-cache `_ensure_symbol_lots` self-heal (post-restart sequence pinned by test), wire≤0 guards, loud terminal-close logs, duck reason/symbol forwarding, engine-side per-symbol lot_sizes map + runner yaml mirror (XAUUSD 100).

## Incident handling (what went right/wrong)

- Right: positions contained and closed within 7 min of discovery (09:23→09:30); roster stopped 09:28Z before the warm XAUUSD M15 candidate (~20:10Z) could trade gold at 1000×-inflated engine scale; account finished +20.24 (no damage); RULE #1 held end-to-end (every close rode the broker socket; legacy direct-session close script NOT used).
- Wrong/lesson: (a) restarting the broker mid-incident re-triggered strategy evals that materialized the (pre-existing) volume bug — next time, sanity-scale-check the first post-restart orders before letting the roster ride; (b) the close tool's first live attempt failed opaquely (rejection reason dropped by duck envelope, no terminal log) — r3/r4 fixed both; (c) builder r1 budget-stalled pre-commit (orchestrator committed with attribution — builder-stall recovery); (d) review iteration budget hit exactly 4 (r1 REWORK → r2 APPROVE → r3 REWORK → r4 APPROVE) — at budget, next REWORK would escalate per SKILL 5.5.

## Live verification (post-deploy 10:26Z)

- Broker healthy (session subscribed, fully_operational, pid 489475); positions count=0.
- Roster running (11 strategies staged, PID 489509); S1 Health lines now carry `warmup=0/50` live; first `[S1 Warmup]` INFO per completed M5 bar captured live 10:30:00Z (EURUSD/XAUUSD/USDJPY/GBPUSD bars=2/50); M5 warmup completes ~14:36Z (M15 candidate ~22:56Z = 10:26 + 50×15min).
- Heartbeat JSON carries strategy_evals_total + strategies_in_warmup (non-default on live counters).

## AC disposition

- **AC1** (eval-trigger root cause + fix; evals>0 progressing): PASS — trigger was never broken (warmup artifact), named + made visible; evals verified progressing live 08:05→09:25Z before the controlled restart.
- **AC2** (smoke position closed or SL-valid): PASS — pos 304874842 closed 09:29:41Z (filled, verified gone) via the NEW IPC surface; the two SEV-1 spillover positions also closed+verified.
- **AC3** (targeted tests + live smoke; Rin): PASS — HR5 targeted only; live smoke = the closes themselves + post-deploy warmup/health verification; rin r4 APPROVE zero MEDIUM+.

## Follow-ups (new/updated)

1. 032fd09e (seeding / warmup tax) stays QUEUED — this incident strengthens its case (M15 candidate lost its whole first day to warmup).
2. NEW: positions relay sl/tp price-scale gap (tp relayed unscaled ×10^5; sl null when inline-attached) + `SYMBOL_n` name artifacts — relay observability card.
3. NEW: b761beaf postmortem correction — r3 wire-volume ruling reversed by 3-fill ground truth; smoke card's "BUY 1 lot" was an artifact misread.
4. NEW (owner conversation): FTMO kill switch administratively DISABLED at startup (demo) — with 74-lot fills possible, demo guardrails deserve an explicit owner decision.
5. Nits: default-lot warning message interpolates effective value (r4 LOW); builder test-count reporting accuracy; legacy direct-session close scripts (close_all_*.py) should be marked RULE #1-noncompliant in headers or removed.
6. Canonical sync: services/ayumi-engine main is local-ahead of its origin (wt/36b7e91f-service) by prior cards' merges + these — push/sync at next canonical housekeeping (unchanged precedent).
