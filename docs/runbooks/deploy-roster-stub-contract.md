# Deploy Roster — Stub Contract (FROZEN, card 38eed310)

**Sprint:** 2026-11-26-ava-ftmo-dreaming Phase 2 · **Card:** 38eed310-09da-45d2-a868-2b66fc774155 (C6)
**Status:** FROZEN stub contract, written against the REAL merged C4 shapes (`build 2ed36450`, receipt `hopper_wave_receipt_v1` in `src/forex_bot/hopper/runner.py _receipt`). Conformance of this contract to the real receipt/staging contracts is a **RIN REVIEW GATE** — a mismatch is never adapter-shimmed; the real shape wins and the delta is documented here.

`scripts/factory/deploy_roster.py` is the roster manifest producer: it converts an
FTMO paper-staging report (`ftmo_staging.json`) joined against the paper roster
artifact into an `ame.slots/1` watched-manifest and drops it ATOMICALLY onto the
engine's watched path. This document pins every input/output shape the producer
relies on. Tests derive their stub fixtures from THIS pinned shapes section.

---

## 1. Inputs

### 1.1 `ftmo_staging.json` — schema `ftmo_paper_staging_v1`

Written by `scripts/factory/ftmo_paper_stage.py` (`--out-report`). Pinned shape
(lines cite the writer at `scripts/factory/ftmo_paper_stage.py`):

| Field | Type | Pinned at |
|---|---|---|
| `schema` | literal `"ftmo_paper_staging_v1"` | ftmo_paper_stage.py:179 |
| `generated_at` | ISO-8601 UTC string | ftmo_paper_stage.py:180 region |
| `symbols` | list[str] (upper) | ftmo_paper_stage.py:186 |
| `candidates_evaluated` | int | ftmo_paper_stage.py:191 |
| `qualified` | list[str] — **candidate_id strings** | ftmo_paper_stage.py:192 |
| `results[]` | `{candidate_id, symbol, checks, qualified}` | ftmo_paper_stage.py:172-174 |

Notes pinned by the writer:
- A `results[]` row carries **no `tf` and no `params`** — the paper roster join
  (§1.2) supplies family/tf/params for slot construction.
- The hopper reads the same file (`_qualifier_count`, runner.py:373-380:
  `len(rep.get("qualified") or [])`) — `qualified` is the single shared
  qualification signal on both sides of this contract.

Producer validation: missing file, non-JSON, wrong `schema`, absent/non-list
`qualified`, or a `qualified` id with no matching `results[]` row → loud
rejection naming the field (exit 2).

### 1.2 Paper roster artifact — schema `demo_roster_v1`

Default path `config/engines/slot-a/demo-roster.yaml` (live sample is the
authoritative shape). Pinned per-strategy row (roster YAML, `strategies:`):

| Field | Type | Example (live) |
|---|---|---|
| `candidate_id` | str, unique | `dc-rsi-m5-eurusd-rnd2026111722-11` |
| `family` | str → becomes the AME slot's `strategy` | `donchian_rsi_grid_v5` |
| `symbol` | str, upper | `EURUSD` |
| `tf` | str `M<minutes>` | `M5`, `M15` |
| `params` | mapping (may be empty) | `{donchian_period: 35}` |
| `enabled` | bool (roster-level; does NOT control the AME drop) | `true` |

Join semantics (FROZEN decision):
- Every `qualified` candidate_id **MUST** resolve to exactly one roster
  `strategies[]` row. Unresolved id → loud rejection naming the id (exit 2).
  Never fabricate a slot for an unresolvable qualifier.
- `symbol` conflict between the staging row and the roster row → loud rejection
  naming `candidate_id` + both symbols (exit 2).
- `tf` parsed as `M(\d+)` → slot `timeframe` int (minutes). Unknown format →
  loud rejection naming `candidate_id`/`tf` (exit 2).
- Slots are emitted in **roster file order** (deterministic, mirrors the
  roster's documented "first N in file order" cap semantics).

### 1.3 `--wave-id` (operator-supplied)

The staging report carries no wave id, so the producer takes `--wave-id`
(required). Slug rule `[A-Za-z0-9_-]+` — the hopper's own envelope rule
(`src/forex_bot/ame_contract_fixture.py:30 WAVE_ID_RE`). It becomes the AME
`hopper_wave_id` and part of every `slot_id` (§2.2). When deploying the
artifacts of a specific hopper wave, pass the wave's `wave_id` from its
`hopper_wave_receipt_v1` receipt (§3).

---

## 2. Output — the AME watched manifest (`ame.slots/1`)

### 2.1 Document shape

```yaml
schema: ame.slots/1
comment: deploy_roster drop — wave <wave_id> (N slots, enabled=false)   # or enabled=true
slots:
  - slot_id: eurusd-5-<wave_id>
    symbol: EURUSD
    timeframe: 5
    strategy: <roster family>
    enabled: false          # DEFAULT; true ONLY under --enable --authorizer <who>
    warmup_bars: 0
    hopper_wave_id: <wave_id>
    params: <roster params dict>
```

Validation is **reused, never duplicated**: the produced document is passed
through the real `src/forex_bot/ame_slots.py parse_slots_config` (:77) before
any write. A `NeverApplyReject`/`SlotConfigError` there → loud exit 2 naming
the parser's own message (field included).

### 2.2 Slot id convention (deterministic, byte-stable)

`slot_id = f"{symbol.lower()}-{tf}-{wave_id}"` — the ame_contract_fixture
convention verified live at `src/forex_bot/ame_contract_fixture.py:106-108`
(`f"{symbol.strip().upper().lower()}-{entry.get('timeframe', 5)}-{entry.get('wave_id', 'unwaved')}"`).
`tf` in the id is the **int minutes** (5, 15 — not "M5"). Re-runs over the same
inputs produce byte-identical manifests: no timestamps, sorted-nothing,
fixed key order, roster file order preserved. A byte-identical re-drop is a
watcher **noop** (content-hash gate), so re-deployment is idempotent.

### 2.3 Enable semantics (AUTO-ENABLE ON HOLD)

- DEFAULT: every slot `enabled: false` — manual approve is the standing
  posture (C4 handoff decision, card 6ecccc48 lineage).
- `--enable` requires BOTH the explicit flag AND `--authorizer <who>`
  (non-empty). The authorizer lands in the emitted log line, e.g.
  `[deploy_roster] ENABLE authorizer=owner wave=<w> slots=N target=<path>`.
- `--enable` without `--authorizer`, or `--authorizer` without `--enable`,
  is a usage error (exit 2). **No other enable path exists.**

### 2.4 NEVER-APPLY keys — enforced at the MANIFEST boundary

Top-level presence of any `NEVER_APPLY_KEYS` member (`mode`, `account`,
`account_id`, `kill_state`, `kill_switch` — `ame_slots.py:38-40`, enforced at
:86) in the PRODUCED hot-drop document is a loud reject via the final
`parse_slots_config` gate. The producer CANNOT emit one by construction:
`build_manifest` is whitelist-built (schema/comment/slots with the 8 allowed
slot keys only) and never copies input top-level keys.

Boundary nuance pinned by implementation (C6): the INPUT schemas legitimately
carry never-apply-NAMED fields — `ftmo_paper_staging_v1` has top-level
`mode: "paper_only"` (ftmo_paper_stage.py:185, a staging-mode label, not the
engine boot mode) and `demo_roster_v1` has top-level `account: ACCT_SLOT_A`
(the roster's account id). An input-level NEVER-APPLY pre-check would
false-positive on every real report/roster, so there is NONE; the hot-drop
gate guards the manifest document only. Mode/account identity/kill-state are
boot-time values and never travel in a drop.

---

## 3. Hopper receipt alignment (`hopper_wave_receipt_v1`, C4 MERGED)

The receipt fields this contract was written against — the REAL merged shapes
(`src/forex_bot/hopper/runner.py`):

| Receipt field | Pinned at | Producer usage |
|---|---|---|
| `schema` = `"hopper_wave_receipt_v1"` | runner.py:503 | alignment tag only |
| `wave_id` | runner.py:504 | §1.3 `--wave-id` source of truth |
| `symbol` | runner.py:505 | informational; per-candidate symbols come from staging rows |
| `gates.ftmo_qualified` | runner.py:512 (`len(ftmo_report.get("qualified") or [])`) | expected slot count sanity signal |
| `gates.ftmo_qualified_ids` | runner.py:513 (`ftmo_report.get("qualified") or []`) | same list as staging `qualified` — the shared join key |
| `staged_config` | runner.py:518 (`str(out_dir / f"paper_ftmo_{wave_id}.yaml")`) | pointer to the staged paper yaml; NOT consumed by the producer |

---

## 4. Drop protocol (atomic — HARD requirement)

- Default target: `config/engines/slot-a/watched/manifest.yaml` — the path
  the engine's `ConfigWatcher` watches (boot + poll wiring
  `src/forex_bot/ame_engine.py:226-242`; canonical path constant
  `scripts/demo_roster_status.py:81`). Live watcher state at contract time:
  1 slot `eurusd-m5-demo`.
- Protocol: write `<target>.new` (full content, fsync) then
  `os.replace(<target>.new, <target>)`. The watcher does an mtime-safe FULL
  read per poll (`ame_config_watcher.py load_watched_doc`) — atomic rename
  guarantees it observes either the complete old or complete new file; it can
  never parse a partial drop.
- The drop REPLACES the watched manifest wholesale (watcher semantics:
  slots absent from the new doc are removed, `SlotTable.apply_config`). Any
  pre-existing slots (e.g. the seeded `eurusd-m5-demo`) do NOT survive a drop
  unless the operator includes them. This is stated so no operator is surprised.
- `--dry-run`: prints the produced manifest YAML to stdout, writes NOTHING
  (no `.new` sibling, no touch of `watched/`), and skips the broker gate (§5)
  — nothing is enqueued, so there is nothing to gate.
- Applied drops land journaled within the watcher poll budget (<5 s p95,
  REQ AME-3; journal mechanism `ame_config_watcher.py:54 ApplyJournal`,
  `:189-192` journaled `applied` entries carry `latency_ms`; `:219 stats()`).

## 5. Broker-health gate (CB1 — Owner re-scope; supersedes session-exclusivity)

Before ANY enqueue (i.e. every non-dry-run drop), the producer queries broker
IPC status via `src/forex_bot/ctrader_broker/client.py BrokerClient` (:59)
`status()` (:73) on the default socket
(`ctrader_broker/config.py:44 default_socket_path`, overridable `--socket`).
Gate passes only when the query SUCCEEDS (broker reachable) AND the status
reports `connected: true`. Failure → refuse loud, no fallback, exit **3**
(mirrors `broker_status_or_die` loudness, client.py:637):

- unreachable/timeout: stderr `BROKER DOWN: <detail>` → exit 3
- protocol error: stderr `BROKER PROTOCOL ERROR: <detail>` → exit 3
- reachable but session down: stderr `BROKER NOT CONNECTED: ...` → exit 3

Nothing is written to the watched path when the gate refuses.
**`--dry-run` is the ONLY skip path** (nothing is enqueued; §4).

## 6. Exit contract

| Code | Meaning |
|---|---|
| 0 | manifest produced (dropped, or printed under `--dry-run`) |
| 2 | usage / malformed input / NEVER-APPLY / parse rejection (field named on stderr) |
| 3 | broker gate refused (reachable-or-connected failure, named on stderr) |

## 7. Rejection matrix (all loud, all name the offending field)

| Trigger | Names | Exit |
|---|---|---|
| staging missing / bad JSON / wrong `schema` | `--staging`, `schema` | 2 |
| `qualified` absent or not a list | `qualified` | 2 |
| qualified id without a `results[]` row | `candidate_id` | 2 |
| qualified id absent from roster | `candidate_id` | 2 |
| symbol mismatch staging↔roster | `candidate_id`, both `symbol`s | 2 |
| roster row `tf` not `M<int>` | `candidate_id`, `tf` | 2 |
| never-apply key in the PRODUCED manifest (final `parse_slots_config` gate) | key name(s) | 2 |
|  (input docs' `mode`/`account` are legitimate schema fields — §2.4 nuance, never a rejection) | — | — |
| `parse_slots_config` rejection | parser message | 2 |
| `--enable` without `--authorizer` (or inverse) | flag name | 2 |
| broker unreachable / protocol error / not connected | broker detail | 3 |

## 8. Conformance ledger (contract ↔ real sources)

| Contract claim | Real source |
|---|---|
| `ame.slots/1` schema tag | `src/forex_bot/ame_slots.py:32` |
| NEVER_APPLY_KEYS set + top-level enforcement | `src/forex_bot/ame_slots.py:38-40`, `:86` |
| `parse_slots_config` reuse | `src/forex_bot/ame_slots.py:77` |
| slot_id convention `f"{symbol.lower()}-{tf}-{wave_id}"` | `src/forex_bot/ame_contract_fixture.py:106-108` |
| wave-id slug rule | `src/forex_bot/ame_contract_fixture.py:30` |
| receipt `hopper_wave_receipt_v1` + pinned fields | `src/forex_bot/hopper/runner.py:503,504,505,512,513,518` |
| staging `qualified` = candidate_id list; hopper reads same | `scripts/factory/ftmo_paper_stage.py:192`; `src/forex_bot/hopper/runner.py:373-380` |
| staging rows carry no tf/params | `scripts/factory/ftmo_paper_stage.py:172-174` |
| roster row shape (candidate_id/family/symbol/tf/params) | `config/engines/slot-a/demo-roster.yaml` (live) |
| watched path + watcher wiring | `src/forex_bot/ame_engine.py:226-242`; `scripts/demo_roster_status.py:81` |
| atomic-rename drop protocol | watched manifest header comment; `ame_config_watcher.py` module docstring |
| journal + latency (<5 s p95) | `src/forex_bot/ame_config_watcher.py:54,60,189-192,219,227` |
| broker fail-closed status gate | `src/forex_bot/ctrader_broker/client.py:59,73,637`; `config.py:44` |

**Deltas found while pinning (C4 merged):** the card's assumed receipt and
staging shapes matched the merged C4 sources and live artifacts — ZERO field
deltas. Two implementation nuances are pinned here rather than shimmed:

1. `ftmo_staging.json` carries no wave id → the explicit `--wave-id` flag
   (§1.3) is the contract instead of inventing a derivation.
2. NEVER-APPLY enforcement is a MANIFEST-boundary gate (§2.4): the real
   input schemas carry never-apply-NAMED fields (`mode` in staging,
   `account` in the roster), so an input-level pre-check would reject every
   real report. The whitelist construction + final `parse_slots_config` gate
   give the same guarantee without the false positive.
