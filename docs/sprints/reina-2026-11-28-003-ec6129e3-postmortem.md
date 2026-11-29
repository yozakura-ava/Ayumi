# Sprint close-out — card ec6129e3 (canonical trade-ledger rebuild, Ayumi)

**Card:** ec6129e3-fc1b-45ae-984b-9ea0b18cebe4 — [BUILD][AYUMI][DATA-CLEANUP] Canonical trade-ledger rebuild — server-truth per-trade dataset with provenance quarantine flags
**Lane:** tsubaki (build) → rin (review) → reina (merge+close). Owner directive 2026-11-27 16:27Z.
**Repo:** /home/<user>/projects/Ayumi

## Summary

Built `scripts/canonical_trades.py`: one canonical, server-truth per-trade dataset for demo account ACCT_SLOT_A, written to `data/exports/canonical_trades_v1.jsonl` (+sha256 sidecar) and `data/reports/truth-reconciliation-2026-11-27.md`. 149 rows: 56 server-source (closed positions with deal truth), 93 reconstructed (ledger-fiction quarantine). Provenance flags enforced per AC2: `reconstructed=93`, `contested=1` (306395478), `entry-unconfirmed=11` (positions whose entry fills are absent from the deals export — entry fields derived from close_position_detail, never silent 0.0/0.0). Reconciliation report decomposes the ~$1,460 balance-vs-reconstruction gap into per-sink numbers (Nov-24 block fiction, 93 ledger-only rows / 55.74 lots, SL slippage, netting, broken runner accounting); server-truth in-window PnL −$707.80 vs −$750.38 account.

## Review trail

- **Rin r1 (2026-11-28 18:2xZ): REWORK** — H1 exit_price was entry VWAP not close-deal execution_price; H2 missing-entry-fill rows emitted silent 0.0/0.0 as `server` with 11 bogus netted-partial flags; M1 report flag accounting contradicted the dataset. Verdict: /tmp/rin-verdict-ec6129e3-r1.md.
- **Rework r2 (tsubaki, commit ee926b4f "fix(trades): r2 rework — exit fill price, entry-unconfirmed quarantine"):** exit_price = close deal's own execution_price; entry-unconfirmed quarantine for missing-entry-fill rows with entry fields from close_position_detail; netted semantics reserved for real multi-fill merges; report regenerated with correct flag accounting (56 server / 93 reconstructed / contested=1 / entry-unconfirmed=11) and corrected exit_price caveat; tests grew 4→7 (exit_price>0 pin, no-unflagged-zero-entry pin, synthetic preledger fixture).
- **Rin r2 (2026-11-28 20:0xZ): APPROVE** — 0 HIGH, 0 MEDIUM, 2 LOW non-blocking. H1/H2/M1 all verified fixed (pos 306812710 entry 159.27 / exit 159.372; zero unflagged zero-entry rows; netted=0 netted-partial=0; report matches data exactly; 7 tests re-run independently, no assertions weakened, 3 added). Verdict: /tmp/rin-verdict-ec6129e3-r2.md.

## Merge + verify (reina, 2026-11-28 20:1xZ)

Merge `--no-ff` build/ec6129e3-canonical-trades @ ee926b4f → Ayumi main **13c64cde3ba18228c0b0f52484ff9fc4be69ad6c** (5 files, +646: scripts/canonical_trades.py, tests/test_canonical_trades.py, data/exports/canonical_trades_v1.jsonl(+.sha256), data/reports/truth-reconciliation-2026-11-27.md). Merge prechecks per merge-sweep-targeting: primary checkout on `main`, clean (untracked data only), local main 0 behind / 10 ahead of origin (no divergence). Post-merge: `git merge-base --is-ancestor ee926b4f main` PASS; scoped tests on main 7 passed in 2.22s; emitter output on main: 149 rows, 56 rows with exit_price>0.

## Post-mortem:

r1's H2 was the sharpest finding: the emitter trusted deal-export completeness — when entry fills were absent from the export window, `entries=[]` silently produced entry_price=0.0/lots=0.0 rows classified as `server` truth, and the volume mismatch from that same gap generated false `netted-partial` quarantine flags — exactly the "approximate rows silently mixed with truth" failure class AC2 was written to prevent. The unit tests only covered the well-formed path, so both the silent-garbage rows and the flag misattribution passed the build gate. Delivered fix in `scripts/canonical_trades.py`: exit price taken from the close deal's own `execution_price` (not close_position_detail.entry_price), and missing-entry-fill positions quarantined `entry-unconfirmed` with entry fields derived from close_position_detail instead of fabricated zeros.

- Artifact citations: `scripts/canonical_trades.py` (entry-unconfirmed branch and exit_price derivation), `tests/test_canonical_trades.py` (7 tests incl. exit_price>0 pin, no-unflagged-zero-entry pin, synthetic preledger fixture), `data/reports/truth-reconciliation-2026-11-27.md` (flag accounting 56/93/1/11, server PnL −$707.80).

**What would have caught this at checklist stage:**

1. An explicit AC2 checklist item — "no row may carry fabricated zero fields (entry_price=0.0/lots=0.0) without a quarantine flag" — with a pre-build assertion over the emitter output, would have caught H2 before Rin.
2. A checklist edge-case line: "verify semantics of each price field against a deal row where entry VWAP ≠ close execution_price (e.g. pos 306812710)" would have caught H1 (exit_price sourced from the wrong detail field) at data-sanity stage.
3. A "report and dataset flag counts must reconcile (netted, netted-partial, entry-unconfirmed appear in both)" checklist check would have caught M1, where the report described a dataset that the emitter summary never printed.
4. Round-1 REWORK findings fold into the checklist above; r2 added the corresponding test pins (tests/test_canonical_trades.py, 4→7 tests).

**What would have caught this at checklist stage (round r2 LOWs):** r2's two LOW notes — paper-mode parity of the exit_price semantics and the falsy-or idiom — are documentation-level invariants; a checklist item requiring "each price/idiom invariant found in review is pinned by a named test or an inline code comment before merge" would have caught both at checklist stage (r2 pinned exit_price and zero-entry cases in tests but left the idiom note unpinned, accepted as non-blocking).

---BUILD-METADATA---
card_id: ec6129e3-fc1b-45ae-984b-9ea0b18cebe4
build_id: ec6129e3-canonical-trades-20261128
builder: "tsubaki (sessions a9e2d634 build r1, 4bdae20e rework r2); orchestrator reina (merge+close)"
build_date: "2026-11-28"
skills_used: [workboard-management, merge-sweep-targeting, workboard-bqes-closeout, workboard-verdict-relay]
tools_used: [exec, workboard-tool-api, sessions_spawn]
allowed_files: ["scripts/canonical_trades.py", "tests/test_canonical_trades.py", "data/exports/canonical_trades_v1.jsonl", "data/exports/canonical_trades_v1.jsonl.sha256", "data/reports/truth-reconciliation-2026-11-27.md"]
models_used: ["zai/glm-5.3-flash (tsubaki build, rin review, reina orchestration)"]
review_rounds: 2
issues_found:
  r1: {critical: 0, high: 2, medium: 1, low: 0}
  r2: {critical: 0, high: 0, medium: 0, low: 2}
total_issues: 5
test_status: pass
time_started: "2026-11-28T17:05:00Z"
time_completed: "2026-11-28T20:15:00Z"
integration_points_touched: 3
base_commit: bc6ade6890f9cc40f31726d3be1744f8a130c1d4
build_commit: ee926b4f236b82f1ff17af87b3883adedf40a5bf
merge_commit: 13c64cde3ba18228c0b0f52484ff9fc4be69ad6c
verified_by: "rin (iter 2/3 APPROVE, 0 MEDIUM+, 2 LOW; clearance data/build-rin-reviews/ec6129e3-fc1b-45ae-984b-9ea0b18cebe4-cleared.json)"
---END-METADATA---
