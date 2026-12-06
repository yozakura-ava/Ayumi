# RSI v2 — Dispatcher Partial-State Incident Note (card 509c9259)

> **Status:** root-cause note + the fail-loud guarantee for RSI v2 dispatcher
> turns that DIE mid-run. Scope: the Ayumi repo's RSI v2 cycle runner and the
> dispatcher-slot audit. The dispatcher AUTOMATION itself (payload, cron, receipt
> semantics) is orchestrator-owned and is NOT changed by this card — see
> "What this card does NOT change" below.

## 1. Symptom (as filed)

RSI v2 dispatcher turns died mid-run and left no record of themselves:

- **2026-11-28 12:41Z** — a valid cycle ledger row exists (cycle 3), but the
  dispatcher's `spot-check-2026-11-28-1241.json` artifact was never written.
- **2026-11-29 00:41Z** — the baseline-gate cells were written to disk (6 cells
  × `COMPLETE.json`/`trades.json` + sha256 sidecars, 24 files), but the gate
  never produced its `baseline-gate-report.json`, `run_manifest.json` or
  `anchor_regression.json`, and there is NO ledger row, NO scorecard and NO
  spot-check. The cycle ordinal was NOT consumed (the next turn became
  cycle 5) and the canonical ledger stayed intact.

Both were **silent** partial-write deaths: the turn ended without producing a
complete record and without announcing that it had failed.

## 2. Root cause (AC1)

Evidence: `cron_run_receipts` for dispatcher job
`d6fd2146-656c-4329-9fa4-af3873b5daf3` (`ayumi-rsi-cycle-dispatcher-daily`,
cron `41 */6 * * *`, UTC), the canonical ledger
`data/rsi/v2-cycle-ledger.jsonl`, the `runs/` tree and
`data/rsi/spot-checks/`.

**The dispatcher receipt status is NOT a cycle-completion signal.** The
receipt records whether the *agent turn* exited cleanly — it says nothing
about whether the cycle produced its artifacts. Evidence:

| slot | receipt | turn duration | artifacts | verdict |
|---|---|---|---|---|
| 2026-11-28 12:41Z | `ok` | **118 s** (normal ≈ 8–9 min) | ledger row only (cycle 3), NO spot-check | turn died after the cycle, before the spot-check |
| 2026-11-29 00:41Z | `ok` | **51 s** | `runs/cycle-20261129-0041/baseline-gate/2026-11-29T0041Z-n005/cells/` — 6 populated cells, but NO gate report / run manifest / anchor regression; NO ledger row, NO scorecard, NO spot-check | turn died inside the gate phase, after the per-cell writes |
| 2026-12-04 00:41Z | `ok` | 193 s | no `runs/` dir, NO cycle row — but a `cycle-open-blocked` marker at 00:43:34Z | **NOT a silent death**: the anchor gate refused the cycle and the refusal was already recorded loudly |
| 2026-12-04 06:41Z | **no receipt at all** | — | nothing | the dispatcher turn never fired / never started |
| 2026-12-04 13:34Z | `interrupted` — `agent run aborted for restart \| OPENCLAW_RESTART_ABORT` | 419 s | — | envelope restart killed the turn; **a retry at 13:44Z then completed the cycle (cycle 24 + spot-check)** |

> **Correction to an earlier draft of this note.** The 2026-12-04 00:41Z slot
> was originally described here as a silent mid-run death. The receipts and the
> ledger disprove that: the turn was *refused* by the cycle-open anchor gate
> and left a `cycle-open-blocked` marker — a fail-closed outcome that was
> already loud. It is kept in the table because it is a useful contrast: the
> slots that were genuinely silent are 11-28 12:41Z, 11-29 00:41Z and 12-04
> 06:41Z. Likewise, the 12-04 13:34Z death was *not* silent, because the
> dispatcher retried the slot ten minutes later and the retry succeeded.

The **common root cause is an agent-turn-level death, not a runner crash**:

1. the turn is killed mid-flight — an OpenClaw restart / session-watchdog
   abort, an envelope failure, or a hard host abort — **or** it never starts
   at all (the 12-04 06:41Z slot has no receipt);
2. the runner writes its durable artifacts progressively (baseline-gate
   cells → scorecard → ledger row → dispatcher spot-check), so a death
   between any two writes leaves a **partial** state on disk;
3. nothing recorded that the turn died. The runner had no
   "I started / I finished" record, so the only durable traces of a dead
   turn were the half-written artifacts themselves — indistinguishable
   from a turn that had not run.

This is why the fix must be **structural** (a record written *before* the
work) rather than an exception handler: a SIGKILLed process runs no handler.

**Not a crash of the runner's own logic:** `find runs -name gate-crash.json`
returns **zero** records across the whole runs tree, so the baseline gate
never crashed with an exception; the 11-29 00:41Z death happened *after* the
per-cell writes but *before* the gate could produce its report and verdict
rows.

**Ordinals stayed consistent** throughout: the ledger's `cycle_number` sequence
is **contiguous 1..32 with no gaps**. That is not luck — `next_cycle_number()`
numbers only rows of kind `cycle` (completed cycles); every `cycle-open-blocked`
and `baseline-gate-verdict` marker carries `cycle_number: null`. A dead turn
therefore consumes no ordinal, and the durable numbering gains neither a hole
nor a skip. This property must be preserved by the fix, which is why the
partial-state rows this card adds also carry `cycle_number: null`.

Note that a *cycle_id* is slot-derived (`2026-11-29T0041Z`) while a
*cycle_number* is a completion counter, so the two do not line up: cycle 4 is
`2026-11-28T1841Z` and cycle 5 is `2026-11-29T0641Z`, with the 11-29 00:41Z
slot absent from the ledger entirely. The absence of a *slot* is visible only
in the cycle_id sequence and in the artifacts — which is exactly why the
dispatcher-slot audit exists.

## 3. The guarantee (what this card implements)

> **A dispatcher turn that dies mid-run leaves EITHER a complete record OR a
> loud, durable partial-state marker. Never silence.**

Two layers, both in `scripts/rsi_v2/`:

### Layer 1 — the ATTEMPT RECORD (`scripts/rsi_v2/cycle_attempts.py`)

Every cycle turn writes an attempt record **before it does any work**
(`data/rsi/cycle-attempts/<attempt-id>.json`, atomic write + sha256
sidecar) and updates it at every phase boundary:

`cycle-open` → `baseline-gate` → `mine` → `filter-lab` → `scorecard` → `commit`

Terminal states: `complete` (a complete record exists), `blocked` (a
fail-closed gate refused the cycle — the refusal is loud through its own
ledger marker), `failed` (the turn died with partial state).

Because the record is written *before* the first step, a hard kill still
leaves an explicit `in_progress` record naming the phase the turn reached.
`CA.stale_attempts()` lists attempts that never reached a terminal status.

### Layer 2 — the loud PARTIAL-STATE LEDGER

`data/rsi/v2-partial-state.jsonl` (append-only, atomic + sha256 sidecar,
**its own ledger** — the canonical cycle ledger stays a pure record of
executed cycles):

- `cycle-failed` — a caught failure: the phase, the error, the attempt
  reference, and an **inventory of the artifacts the dead turn left on
  disk**. Nothing is deleted; the leftovers are DECLARED.
- `slot-incomplete` — the dispatcher-slot audit found a slot whose
  artifacts are missing.

Every partial-state row carries `cycle_number: null`: **a dead turn consumes
no ordinal**, so the durable cycle numbering never gains a hole and never
skips a number.

### Layer 3 — the dispatcher-slot audit

`scripts/rsi_v2/cycle_attempts.py --ledger <path>` audits the expected slot
grid (`41 */6 * * *` UTC → 00:41/06:41/12:41/18:41Z) against the artifacts
that actually exist. A slot is complete only when a cycle ledger row covers
it, the scorecard that row references exists, and
`spot-check-YYYY-MM-DD-HHMM.json` exists. Anything else is incomplete and is
appended to the partial-state ledger (idempotently — an already-marked slot
is not marked twice).

This layer closes the hole Layer 1 cannot: a turn that died **before the
runner started** (e.g. the 2026-12-04 06:41Z slot, which has no receipt at
all) leaves no attempt record — only the audit can see it.

The runner CLI runs the audit **before** each cycle
(`--no-audit-prior-slots` opts out). The audit is loud but **never fatal**:
a broken audit must not stop a live cycle.

**Nothing is ever fabricated.** A missing artifact stays missing; the audit
reports it as missing (card AC4).

## 4. Operator procedure

```bash
# 1. Is any dispatcher slot incomplete? (exit 1 if so; writes the loud row)
python3 scripts/rsi_v2/cycle_attempts.py \
  --ledger data/rsi/v2-cycle-ledger.jsonl \
  --spot-checks data/rsi/spot-checks

# 2. Which turns died mid-run (attempt records with no terminal status)?
python3 -c "import sys; sys.path.insert(0,'scripts'); \
from rsi_v2 import cycle_attempts as CA; \
from pathlib import Path; \
import json; print(json.dumps(CA.stale_attempts(Path('data/rsi/v2-cycle-ledger.jsonl')), indent=2))"

# 3. What did the dead turn leave behind? (the leftover inventory)
python3 -c "import json,sys; \
[print(r['reason'], '->', json.dumps(r.get('leftover_artifacts', []), indent=2)) \
 for r in (json.loads(l) for l in open('data/rsi/v2-partial-state.jsonl')) \
 if r.get('kind')=='cycle-failed']"
```

**Reading the result:** a `cycle-failed` row names the phase and the error; a
`slot-incomplete` row names the missing artifacts. Either one means the
dispatcher turn did not complete — investigate the same day (runbook: "a
cycle that produces NO artifact is a FAILURE, not a no-op").

## 5. What this card does NOT change

- **The dispatcher automation** (payload, cron expression, agent). The
  automation lives outside this repo and is orchestrator-owned. This card
  deliberately does NOT change it: the repo-side guarantee holds regardless
  of what the dispatcher payload says, because the attempt record is written
  by the RUNNER and the slot audit runs from the runner CLI.
- **The canonical cycle ledger's semantics.** It remains a pure record of
  executed cycles plus its own typed markers. The partial-state rows live in
  their own ledger so a dead turn can never be mistaken for a cycle.
- **No backfill.** Nothing is re-created for the dead slots. The historical
  slots stay exactly as they are and are reported as incomplete by the audit:
  2026-11-28 12:41Z (ledger row present, spot-check missing), 2026-11-29
  00:41Z (no ledger row, partial gate artifacts), 2026-12-04 06:41Z (nothing
  at all).
- **The receipt semantics.** A dispatcher receipt marked `ok` still does not
  prove the cycle completed; the partial-state ledger is now the signal that
  does. Changing the receipt contract is an orchestrator-side decision and
  is filed as a follow-up, not silently assumed here.

## 6. Verification

`tests/unit/rsi_v2/test_cycle_attempts.py` (12 tests) covers: the attempt
record exists before any work; a hard-kill-shaped `in_progress` record is
discoverable as stale; a successful cycle leaves NO partial-state row; a
caught failure appends the loud row; the row consumes no ordinal (the next
cycle still gets ordinal 1); a pre-flight refusal and an anchor-gate block
leave no partial state; the slot audit reports a missing slot loudly and
fabricates nothing; the audit is idempotent; a complete slot is not
flagged; and the cron slot grid + grace window keep a still-running slot
from being called dead.

`tests/unit/rsi_v2/test_cycle_runner.py` (20 tests) is the regression check
for the runner change (the existing "no ledger row on failure" contract is
preserved: the canonical cycle ledger is untouched by a failed turn).
