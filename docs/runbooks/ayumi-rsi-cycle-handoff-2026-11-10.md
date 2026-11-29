# RSI Cycle Handoff — Invention Lane Operating Contract

> **Provenance note**: this runbook was created 2026-11-17 to carry Owner's standing
> **RSI retest clock** rule (relayed by Ava 16:21Z; ruling 16:18Z). The dispatcher
> payload is the canonical source for the live rule; this file pins it in-repo.
> Cycle artifacts referenced here live under `data/rsi/`.

## 1. Cycle cadence and ownership

- RSI invention loop runs **4x/day** at **00:05 / 06:05 / 12:05 / 18:05 UTC** (owner rule 2026-11-17).
- Dispatcher: Ava's RSI cycle payload. Runner: `scripts/rsi_cycle_runner_*`; per-cycle
  review artifacts land at `data/rsi/cycle-<id>*.json`; append-only log `data/rsi/cycle-log.jsonl`.
- Factory consumption (Reina): hopper intake must absorb rising proposal volume; rotate
  factory lanes (wave grids) so review/research capacity is not starved.

## 2. Standing rule — RSI RETEST CLOCK (Owner, 2026-11-17 16:18Z, binding)

1. **Findings ledger**: `data/rsi/findings-ledger.json` — **append-safe** (append entries,
   never rewrite history; consumers merge by finding id).
2. **Default retest trigger**: any recorded finding is automatically retested once
   **+500 new trades** of post-recording data have accrued since the finding's recording
   point (configurable upward per finding, never downward without owner sign-off).
3. **Outcomes** (exactly one per retest, recorded in the ledger against the finding):
   - `CONFIRMED` — effect persists on the new data; evidence strengthened.
   - `FALSIFIED` — effect does not reproduce; finding demoted, dependents flagged.
   - `DEEPENED` — effect reproduces only under a subset/condition; finding split with
     the narrowing recorded.
4. **Post-recording data only**: retests score exclusively on data recorded AFTER the
   finding's timestamp. No retro-fitting, no re-baselining against the original window.
5. **Seeded**: the ledger was seeded from the 2026-11-17 findings batch (7 findings,
   dispatcher payload). Seed provenance: Ava relay 2026-11-17 16:21Z.

## 3. Consumer contract (factory / hopper / tournament lanes)

- `CONFIRMED` findings are durable edge evidence: candidates citing them keep full credit
  in review; confluence scoring may weight them (per G3-lite vocabulary rules).
- `FALSIFIED` findings: dependent strategies must be re-scored; findings feeding gate
  calibration get a rin review before any scoring change (frozen-gates rule applies).
- `DEEPENED` findings: consumers cite the narrowed form only.
- Retest outcomes NEVER auto-modify frozen mid-funnel scoring before Wednesday
  (owner freeze 2026-11-17); post-Wednesday recalibration goes through rin + owner beat.

## 4. Change control

- Cadence, trigger size, or outcome vocabulary changes are **owner decisions** (Owner
  via Ava). Everything else about the loop is factory-operational.
