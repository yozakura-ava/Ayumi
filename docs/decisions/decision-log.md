# Ayumi Decision Log

Decisions that affect project direction. Newest first.

---

## 2026-07-13

### D-001: FTMO Account Type Locked
- **Decision:** FTMO 1-Step Standard, $10,000 starting balance
- **Rationale:** No minimum trading days, 90% profit split, 3% daily DD, 10% total DD
- **Made by:** Owner

### D-002: Repo Cleanup — Delete Dead Code
- **Decision:** Delete `src/forex_trading/`, `src/crypto/`, `docs/media/`, `_archive/`, deprecated scripts
- **Rationale:** 175 files / 39K lines of dead code causing confusion. Can rebuild from scratch if needed.
- **Commit:** `9fa2fd8`

### D-003: Canonical Roadmap Established
- **Decision:** `docs/roadmaps/ayumi-master-roadmap.md` is the single source of truth. All prior plans superseded.
- **Rationale:** 6+ prior plan docs with conflicting information. Need one canonical reference.
- **Commit:** `fc07433`

### D-004: CDN Download Scripts Deprecated
- **Decision:** `scripts/download_dukascopy.py` and `scripts/download_dukascopy_crisis.py` deleted. All data download via Docker SDK harvester (`tools/dukascopy-harvester/`).
- **Rationale:** CDN script was unreliable. Docker SDK uses official JForex SDK with proper rate limiting.
- **Commit:** `a20baf5`

### D-005: Paper Trading on cTrader Demo
- **Decision:** Phase 3 validation runs on cTrader demo account, not local paper trading.
- **Rationale:** Validates full execution path (signal → confidence → position sizing → cTrader order → TP/SL → risk guard) simultaneously.
- **Added to roadmap:** Phase 3 updated.

### D-006: Docker `--network host` Required
- **Decision:** All Docker harvester runs must use `--network host` flag.
- **Rationale:** Fixes Cloudflare/DNS issue that caused JNLP 404 from inside containers.

### D-007: SRF Infrastructure Fixes
- **Decision:** Restore `strategy_legacy.py`, fix SRF factory call, fix DB schema, gitignore QA output
- **Rationale:** Cleanup commit deleted `strategy_legacy.py` which 5 files import. SRF CLI passed instance instead of callable. DB had NOT NULL columns the insert code didn't populate. QA validator wrote to file that dirtied git tree.
- **Commits:** `51fc2d3`, `f252086`, `24041e4`

### D-008: ttc_xauusd "PF=8 Anomaly" Was Fiction
- **Decision:** No look-ahead bug investigation needed. Actual SRF data shows PF=2.25, WR=47.3%.
- **Rationale:** Research doc `strategy-optimization-research.md` reported PF=8 based on stale or incorrect data. Live DB query confirms PF=2.25. Roadmap task 1A.1 can be skipped.

### D-009: GBPUSD Data Is Current
- **Decision:** GBPUSD data is NOT stale (contrary to initial inventory). Data runs to Jul 2026.
- **Rationale:** DuckDB query confirms 117M ticks with recent timestamps. Roadmap updated.

### D-010: Archive Superseded Docs
- **Decision:** Move all superseded plan/forex/research docs to `docs/_archive/`. Delete obvious junk (copy-trading, TikTok, marketing). Card `7843e2e5` tracks harvesting remaining nuggets.
- **Rationale:** 90+ stale docs causing confusion about what's current. Single source of truth must be obvious.

### D-011: Phase 1A Sweep Results
- **Decision:** killzone_momentum XAUUSD H1 is the primary tuning candidate. Deprecate donchian_atr_trend and bb_rsi_reversion. Card volatility_squeeze zero-trade bug (`269887b8`).
- **Rationale:** 64-run sweep completed. Only killzone_momentum on XAUUSD shows meaningful edge (PF=21.5 H1, PF=5.5 M5). FX pairs are weak across all strategies. Two strategies produce zero trades due to detection bugs.

### D-012: USDJPY Data Still Missing
- **Decision:** USDJPY harvest has not succeeded. Single smoke-test file contains flat M1 bars (not real ticks). Needs fresh harvest attempt.
- **Rationale:** Docker harvester stopped. No container running. JNLP connectivity was intermittent. Must restart harvest with proper configuration.
- 2026-11-03 — Global trades/day cap is PROVISIONAL (owner note): revisit before any higher-frequency admission — see trades-per-day-cap-provisional.md
- 2026-11-13 — **Tournament DEFERRED (Owner, binding)** until data collection and the strategy engine (everything up to the tournament) are operational. Supersedes the rev-9 "backtest + ML green" condition. Recorded in roadmap rev 10. Deprioritized: b49034e4 track, first-runs matrix, smoke guard e4e9ffb8, node re-pair urgency.
- 2026-11-13 — **CI red root-caused**: two test defects (session_resolution full-suite ordering, 0ee8374e; TestDailyReset UTC/Toronto flake) — NOT product regressions. Card cdbc2419 dispatched same day. Evidence: workspace `data/audits/ayumi-audit-2026-11-13/ci-redroot.md`.
- 2026-11-13 — **Data-path rulings (Owner, ask_user)**: (1) fx import gate widened now — Nov 6 unfreeze covers imports; (2) host test-lane deps install at security-swept validated versions only (malware + no unpatched high/critical CVEs, latest safe versions, subagent sweeps); (3) xeon updater RETIRED — all updating on primary-host; 04c0560e store direction confirmed; xeon export-only for history migration. Tournament deferral reaffirmed. Sprint `2026-11-13-data-engine-recovery` opened with merge hold (no main merges until CI green run observed).
