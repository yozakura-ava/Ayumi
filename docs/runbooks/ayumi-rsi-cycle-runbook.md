# Ayumi RSI Cycle — Canonical Standing Protocol

> **Status: CANONICAL.** This file is the standing protocol for the RSI research cycle
> (automation `ayumi-rsi-cycle-dispatcher-daily`, id `388fb10b-5a36-4650-b957-3e1699621bc2`).
> The automation payload is deliberately a SHORT POINTER to this file — do not re-inline the
> charter into the payload (inline expansion is the suspected cause of the scheduled-path
> silent no-ops diagnosed 2026-11-17, debt card ca86033a-0a7f-493a-abee-5992c727c607).
> Edits to this file: Ava-authored, workboard-carded; owner rulings override.

## Session anchor (MANDATORY — read first)

**Repo root: `/home/<user>/projects/Ayumi`.** EVERY relative path in this protocol resolves
against THAT root — never against the session cwd. Automation sessions boot in
`~/.openclaw/workspace`, where none of this data exists; that path mis-anchor is the root
cause of the 2026-11-17 data-blind cycles (12:05Z + 18:05Z: honest cycles, "no data on this
host", artifacts written to the wrong root).

- DuckDB (single live store): `/home/<user>/projects/Ayumi/data/ayumi_market.duckdb` —
  access via `/home/<user>/projects/Ayumi/.venv/bin/python` (duckdb module installed
  there; system python3 does NOT have it).
- Spot-checks (absolute): `/home/<user>/projects/Ayumi/data/rsi/spot-checks/` — a cycle
  writing its artifact to any other root is a DEFECT.
- Findings ledger: `/home/<user>/projects/Ayumi/data/rsi/findings-ledger.json` (canonical;
  seeded with the 2026-11-17 findings).
- Proposals: `/home/<user>/projects/Ayumi/data/hopper-queue/pending/`.

Base procedure: `~/.openclaw/workspace/docs/runbooks/ayumi-rsi-cycle-handoff-2026-11-10.md`
("Autonomous management design"), with the rulings below applied.

## Mission (three lanes, priority order)

1. **NEW STRATEGY TECHNIQUES** — invent/propose strategy families that work well AND trigger
   routinely (≥20 trades per trading month; M30 or lower favored); output = preregistered
   proposals into `data/hopper-queue/pending/`.
2. **CONFLUENCE MINING** — data + trade histories → confidence-engine factors; preregistered
   proposals + evidence; analysis only, NO live-config changes.
3. **Knob/improvement cycles on the ACTIVE HOLDOUT** (2026-10-28..last-complete-bar; burnt
   pre-2026-10-28 OOS NEVER re-selected).

## Owner research priority #1 (Owner 2026-11-17T16:22Z) — MTF macro-trend overlays + VWAP

Test on BOTH lanes:
- **(a) LANE-2 FIRST (cheap, immediate):** reclassify the pooled IS trade history by
  higher-timeframe alignment at entry — longs only when price > 200EMA(1H) / > 200EMA(4H) /
  combo >50EMA(1H) AND >200EMA(4H), inverse for shorts — and compare R distributions
  (aligned vs counter vs unfiltered) as confidence-factor evidence; likewise
  distance-to-255VWAP (M15 and below) as S/R interaction factor (approach/rejection/breakout
  behavior).
- **(b) LANE-1:** family proposals = existing validated entry logic + HTF trend gate variants;
  and 255-VWAP-anchored scalping families (VWAP as dynamic S/R: fade extensions toward band,
  or momentum through band), M15-and-below, ≥20 trades/month bar still applies.
- **DATA NOTE:** 1H/4H EMA gates need deep H1 history (majors H1 currently thin — flag depth
  limits honestly per window; 4H derives deterministically from M15/M30 via the 211aed5f
  resample machinery; VWAP needs the volume column — verify tick-derived volume integrity
  first). Every variant preregistered; same floors; findings enter the retest ledger.

## Retest clock (Owner 16:18Z, standing)

Findings are provisional. Maintain `data/rsi/findings-ledger.json` (append-safe):
`{id, hypothesis, verdict, effect, evidence_n, pool_size_at_record, recorded_at,
retest_threshold}`; default retest trigger +500 NEW pooled trades (owner-tunable); outcomes
CONFIRMED/FALSIFIED/DEEPENED; post-recording data only; never silent expiry. Seed from the
2026-11-17 findings (`data/hopper-queue/pending/confluence-mining-20261117.json`, 7 findings).

## Cadence & artifacts

4 cycles/day (every 6h, :05 UTC). Per-cycle artifact
`data/rsi/spot-checks/spot-check-YYYY-MM-DD-HHMM.json` (no overwrites); last-cycle daily
rollup `spot-check-YYYY-MM-DD.json`. Rotate lanes (invention → confluence → knobs); a due
retest or the MTF priority takes precedence in its lane's next slot.
**A cycle that produces NO artifact is a FAILURE, not a no-op — investigate same-day.**

## Standing rules

- (a) ACTIVE HOLDOUT 2026-10-28..last-complete-bar, purge/embargo ≥1wk (card 8a35e3d9);
  burnt OOS never re-selected.
- (b) Level (b): frozen floors; NOTHING applies to live config; live-config owner-gated always.
- (c) Ayumi-scoped only.
- (d) Floor: 20 trades per trading month.

## Cycle mechanics

Read latest reviews + spot-checks + findings-ledger due-list; Rin backlog check (SLA >24h
auto-priority); max 1 in-flight build unit (HR14); on Rin APPROVE with verdict: orchestrator
merge. Data: DuckDB-direct sha-pinned snapshots (ddc7e36f); never stale CSVs without flagging.

## Tournaments

Tournament lane owns firing.

## Guardrails

No in-run retry after exec-budget abort; one mutation → read-back; claim tokens verbatim
(HR52); scoped searches (HR50); workboard-management preflight before `workboard_*`; HR5
targeted tests only.

---
*Charter history: ONGOING LOOP per Owner 2026-11-17T10:53Z · level (b) per Owner
2026-11-16T14:31Z · charter expanded 2026-11-17T00:25Z · retest clock 16:18Z · MTF priority
16:22Z · extracted verbatim from the automation payload to this file 2026-11-17T18:5xZ by
Ava (card ca86033a).*

## V2 PROTOCOL (2026-11-23 22:45Z) — analyze-first loop; supersedes grid-spray lanes

Owner pivot (Owner 2026-11-23 15:45Z, card 260de0f4): analyze successes AND failures for
collaborative evidence, expand strategy styles, add confluence markers as bad-trade filters,
meta-analyze the process, counter the LLM "average trained response" mode. Spec:
docs/specs/ayumi-rsi-cycle-v2-1.1.0.md (approved; ledger docs/specs/rsi-cycle-v2-approvals.md).

### INTERIM GUARD (until B1a/B1b/B1c cards land — check workboard `rsi-cycle-v2` wave1)
If the tft_raw / tft_trade_v1 substrate is absent (probe: table list in data/ayumi_market.duckdb),
DO NOT run the legacy three-lane grid cycle. Emit a one-line heartbeat to
data/rsi/v2-cycle-ledger.jsonl: {"ts": <now>, "phase": "awaiting-b1", "note": "v2 substrate not
landed"} and end the turn. No factory generation, no wave churn.

### V2 CYCLE (once B1c declares B2-readiness)
1. MINE (B2): failure/success contrast queries over tft_trade_v1 (per spec §6): top divergent
   features between winning and losing trades; emit findings rows to the ledger with effect
   sizes and cell counts, never bare correlations.
2. FILTER LAB (B3): evaluate candidate confluence markers as bad-trade filters on the replay
   base; pre-registered gates per spec (min cell counts, split-stability); each candidate gets
   verdict promote-to-proposal | reject-with-reason in the ledger. NO gate tuning inside a cycle.
3. SCORECARD (B5): append cycle metrics to data/rsi/v2-scorecard.json: proposals made, filters
   rejected, base coverage %, anti-average indicator (style diversity entropy).
4. KILL-LINE: the N=3-cycles meta-test per spec §9 runs automatically at cycle 3, 6, ... —
   if it fails, the loop enters proposals-only mode (no promotion candidates) and surfaces to
   the owner queue. This kill-line is PRE-AUTHORIZED (spec-approved); no owner wait.
5. OWNER SURFACE: only three things ever wait on Owner — (a) ship-time: promoting a filter/
   style into the LIVE roster (production approval explicitly NOT granted in the ledger);
   (b) Tier C external data sources (B7); (c) budget beyond the compute envelope. Everything
   else (mining, evaluation, rejection, kill-lining, ledger writes) runs in this cycle turn.

### ANTI-AVERAGE DIRECTIVE
Each cycle must include at least one deliberately divergent probe (a style or parameter region
the LLM prior would not naturally sample — record which and why); progression is tracked in
the scorecard so drift back to the mean is visible, not just asserted.

*Authored: Ava (orchestrator), git-committed; spec remains the authority where they differ.*

---

## STATE UPDATE 2026-11-24 (evening close-out, Ava)

The INTERIM GUARD above is RETIRED: the v2 substrate is landed. Current wave state:

**Wave-1 LANDED (all merged + Rin-approved):**
- B1 replay + tft_trade_v1 + consumer contract (merge c431a713): deterministic per-cell replay, 8,316 rows / 8 cohorts real build, contract.py read gate
- B1a live per-trade emission (merge 43a2ae4b): RSI_V2_LIVE_ARTIFACTS_DIR env on the roster unit, LOUD-not-fatal, exactly-once
- Late-fill emission fixes (merges 1b202479 + 40711446; engine f7713810 + 4ff4f9ee): notify_late_fill seam + applied-Order positionId propagation — fill AND close rows now emit for the dominant late-fill mode; attach stays flag-gated OFF (late_fill_attach_sl_tp, owner risk decision only)
- Live proof: code-verified through real callbacks; first live-signal confirmation tracked on card e40e29ba (event watch armed; manual broker trades do NOT exercise the path — engine emits only for its own dispatched orders)

**Wave-2:**
- B2 mining job + backlog v2 intake LANDED (merge 3ad67a48; design docs/designs/rsi2-b2/, 8 orchestrator rulings on card cbb10b9a)
- FIRST REAL MINING RUN (batch aad7e665, report data/reports/rsi2-first-mining-run-2026-11-24.md): 300 splits, 2 calibration-pass (one sq-vol 02:00 signal, unstable halves), 298 quarantined, 0 backlog intake — honest zero-pass per spec §10 A4
- Queued: B3 filter lab (0be893a9), B5 scorecard (eac5cf3c)

**Batch-tool ops (repo-side, cpu_guard, NO roster restart needed for mining):**
```
# 1. regenerate the anchor replay (deterministic; durable inputs: frozen CSV data/exports/market_bars/ + recorded cycle reviews data/rsi/)
.venv/bin/python scripts/rsi_v2/replay.py --out runs --anchors
# 2. build the tft_trade_v1 table (expect 8316 rows / 8 cohorts / 0 refused / spread_percentile excluded)
.venv/bin/python -c "import sys; from pathlib import Path; sys.path.insert(0, str(Path('scripts').resolve())); from rsi_v2.tft import build_tft; build_tft(run_dir=Path('runs/<run-id>'), out_dir=Path('runs/tft-real-<date>'), repo_root=Path('.').resolve())"
# 3. mine (seed pinned; profile + immutable partition registry land in out-dir + data/rsi/partition_registry.json)
.venv/bin/python scripts/rsi_v2/mine.py --tft-dir runs/tft-real-<date> --out-dir runs/mining-<date>-N
```

**Roster restart gate:** roster restarts remain Ava-only sanctioned. Deploy = cherry-pick into /home/<user>/services/ayumi-engine + cmp parity on the touched files + systemctl --user restart ayumi-demo-roster.service + parity/error check (grep 'parity=ok' count 8, zero ERROR/Traceback; 'eval_errors=0' INFO lines are benign grep bait — exclude them).

**Readiness note:** both `what_would_move_it` items from rsi-cycle-v2-readiness-1.1.0.yaml have since landed (B0 coverage manifest in-repo at data/bqes2/rsi2-b0/coverage-manifest.json; first calibration-passing mining run 2026-11-24) — a readiness re-score is a candidate follow-up card, not silently updated here.

---

## STATE UPDATE 2026-11-25 (B6-1 v2 cycle runner landed, card 217e0657)

The V2 CYCLE (§above) has a RUNNER ENTRY: `scripts/rsi_v2/cycle_runner.py` —

```
.venv/bin/python scripts/rsi_v2/cycle_runner.py --cycle-id <id> \
  --tft-dir <tft_trade_v1 dir> --backlog-dir <backlog v2 dir> \
  --out-dir <cycle workspace> --probe-what <what> --probe-why <why>
```

- **Cycle-open gate (fail-closed):** without `data/rsi/v2-anchor-set.json`
  the runner BLOCKS (exit 2, ledger marker row, no cycle ordinal consumed).
  That manifest is recorded ONLY via the ORCHESTRATOR-RUN
  `scripts/rsi_v2/anchor_set.py record` action at a SUSTAINED-clean
  boundary (predicate: `scripts/rsi_v2/clean_boundary.py` — per-symbol M5
  freshness ≤330s held ≥30min + ≥2 consecutive on-schedule closes ≤30s of
  the 5-min boundary); hash-unchanged is verified at EVERY cycle-open
  (replacement = loud block + defect-card instruction). Builders never
  record anchors; gapped-bar recording is impossible by construction.
- **Cycle numbering:** durable + monotonic in
  `data/rsi/v2-cycle-ledger.jsonl` (append-only; duplicate ordinals refuse;
  marker rows never consume an ordinal).
- **Composition:** MINE (B2 `mine.py`, zero-pass valid) → FILTER LAB (B3
  `convert.run_cycle`, per-cycle ledger under `data/rsi/conversions/`) →
  SCORECARD via the landed B5 pure builders with the REAL
  `meta_test_records` feed (B3 verdict → survival endpoint: CONVERTED →
  tested+survived; NOT-CONVERTED → tested+failed; INERT/HALT → no floor
  outcome). The N=3 kill-line consumes the runner's durable cycle ordinal.
- **Interior guard:** every cycle ledger row + the published scorecard
  carry a `feed_quality` provenance block (cycle-close integrity check over
  consumed artifacts; unverified/degraded is flagged, never silent).
- **Cycle-3 guard:** a cycle completing without a verifiable scorecard
  emission is a LOUD failure (stderr + `scorecard-emission-missing` ledger
  marker + non-zero exit); cycle 3 cites Rin INFO-3 verdict-window
  semantics. Cycle 3 can never be skipped silently.
- **Anti-average:** `--probe-what/--probe-why` are REQUIRED per cycle and
  recorded verbatim on the ledger row.

*State row authored by the B6-1 builder session per card 217e0657's
allowed_files (STATE UPDATE row only); owner rulings override.*

---

## SUPERSESSION CHAIN HAND-OFF (card ca88b010, 2026-12-16)

After an AUTHORIZED supersession the manifest's hash changed on purpose, so
the hash-unchanged gate blocks every cycle-open naming the old recorded
hash. The ONLY path out is the orchestrator-run hand-off action:

```
.venv/bin/python scripts/rsi_v2/anchor_set.py rechain \
  --manifest data/rsi/v2-anchor-set.json \
  --cycle-ledger data/rsi/v2-cycle-ledger.jsonl \
  --instruction-card <full UUID> --instruction-note <non-empty note>
```

It appends exactly ONE `anchor-rechained` row (runner row schema,
no ordinal consumed) carrying from_hash/to_hash/instruction/provenance.
All conditions are checked UNDER the append lock immediately before the
append: supersession-2 manifest with full provenance; to_hash recomputed
from the manifest on disk (any `--to-hash` on the command line is
IGNORED); chain exactly one manifest behind; no prior hand-off for the
same to_hash; the archive present with matching sha256. Any miss refuses
loudly and writes nothing. At the next cycle-open the prior hash is the
latest row among `cycle` and `anchor-rechained`; the hash-unchanged gate
itself is UNCHANGED — a manifest changed again still blocks loudly.
Hand-editing the ledger remains forbidden. ORCHESTRATOR-RUN: builders
never execute rechain, and never against the live ledger.

## Do not launch the runner from the schedule until card 5f62d261 merges (2026-12-16)

The scheduled cycle of 2026-12-16T1241Z replayed the four OOS anchor cells
over the ACTIVE HOLDOUT (2026-10-28..2026-12-15) instead of the recorded
2026-04-01..2026-10-27 window: the cycle-open gate imported
`rsi_cycle_runner_stageb` (which binds `WINDOWS` from the `RSI_*` envs at
import) before the baseline gate pinned the anchor windows, so the pin was a
no-op. Card 5f62d261 fixes this — the gate no longer imports the replay
module, and the baseline gate refuses (named `AnchorWindowGuardError`, before
any bar is replayed) unless the imported module's `WINDOWS` equal the
manifest anchor windows for IS and OOS, both bounds. Until that card is
merged and AC3 is observed on main, do NOT enable or launch the
`ayumi-rsi-cycle-dispatcher-daily` schedule; a launch also re-exposes the
holdout. The 12:55Z artifacts and ledger rows are evidence only — never used
for selection (disposition pending Craig/Ava).
