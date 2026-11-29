# CB3-lite Drain — Launch + Resume Runbook (card 4347c1e3)

Status: **code shipped, window NOT scheduled by this card.** The combined
bridge-restart window (triage fix 0c3fb6b0 + CB3-lite together) is
**OWNER-GATED** (Owner) and **TRIAGE-GATED** (0c3fb6b0 verdict) and stays
orchestrator-owned. This runbook exists so the window can execute + resume
safely WITHOUT its original spawner (gateway reaper kills session
descendants ~20–30 min post-spawn; the drain must survive that).

Wire surface: `fetch-trendbars` (frozen paged contract — see
`src/forex_bot/ctrader_broker/protocol.py`, CB3-lite section). Store writes
go ONLY through the engine single-writer class
(`storage.market_duckdb_writer.MarketDuckDbWriter`, idempotent upsert on
(symbol, timeframe, ts)). Gap-window context: `data/bqes2/ef9b7775-*/BACKFILL-DOSSIER.md`
(gap tables A freeze-core / B pre-freeze / C post-recovery seams / D M5 layer).

## Preconditions (all must hold before launch)

1. Deploy window gates: owner YES + triage verdict GREEN (0c3fb6b0).
2. The bridge process is RUNNING and healthy (`python3 -m ctrader_broker`
   surface restarted WITH the CB3-lite dispatcher wiring; verify:
   `python3 -c "from ctrader_broker.client import BrokerClient; print(BrokerClient().ping())"`.
   A bridge WITHOUT the fetch-trendbars handler answers
   `E_NOT_CONNECTED unhandled method` — stop, escalate; do NOT improvise).
3. Live engine/writer STOPPED for the drain's duration (single-writer lock
   must be free; the runner exits 3 otherwise — that is TRANSIENT, not fatal).
4. You know the drain window(s): e.g. dossier gap tables
   `2026-11-18T00:00Z → <now>` per symbol/TF (M5 layer D included).

## Launch recipe — transient systemd user unit (survives its spawner)

Why: a process started plainly from an agent session is a session
descendant and gets reaped with it. `systemd-run --user` parents the unit
to the **user manager** (`user@.service`), not the spawner's cgroup — the
drain survives spawner death and is journal-forensic.

```bash
# Substitute the real window + symbols; repeat --symbol/--timeframe as needed.
systemd-run --user --unit=ayumi-cb3-drain --collect \
  -p Restart=on-failure -p RestartSec=30 -p SuccessExitStatus="1 2" \
  /home/<user>/projects/Ayumi/.venv/bin/python \
  /home/<user>/projects/Ayumi/scripts/drain_trendbars.py \
  --db /home/<user>/projects/Ayumi/data/ayumi_market.duckdb \
  --symbol BTCUSD --symbol ETHUSD --symbol EURUSD --symbol GBPUSD \
  --symbol USDJPY --symbol XAUUSD \
  --timeframe M5 --timeframe M15 --timeframe M30 --timeframe H1 \
  --start-ts <epoch> --end-ts <epoch> \
  --broker-socket /home/<user>/projects/Ayumi/data/ctrader-broker.sock \
  --call-timeout-s 30 \
  --rider-sink /home/<user>/projects/Ayumi/data/ops/cb3-drain-lifecycle.jsonl
```

Notes:
- `--collect` garbage-collects the unit after it finishes; the journal
  survives (`journalctl --user -u ayumi-cb3-drain`).
- `Restart=on-failure + RestartSec=30` implements the exit-3 discipline:
  the runner exits **3** (writer lock held / broker unavailable / session
  down mid-drain) and the unit restarts with backoff.
  `SuccessExitStatus="1 2"` (quoted — ONE property value, space-separated
  list) marks exit 1 (internal) and 2 (CLI usage) as clean for the
  restart policy, so the unit ENDS instead of looping every 30 s — this
  is what makes the exit table below true as shipped (r1 review MEDIUM-1).
  Exit 0 ends the unit normally. On 1/2, read the journal and escalate
  on-card.
- Paths above assume the canonical checkout root
  `/home/<user>/projects/Ayumi`; adjust `--db`/scripts path if the
  merged code lands elsewhere.

### Spawner-survival proof (dry round-trip, no broker needed)

```bash
# Spawner dies immediately; the unit must survive it:
systemd-run --user --unit=cb3-recipe-verify --collect \
  /bin/sleep 20 &
sleep 0.3; systemctl --user is-active cb3-recipe-verify   # → active
journalctl --user -u cb3-recipe-verify --no-pager -n 3
# Verified live 2026-11-20 on <host> (proof artifact: see card evidence;
# probe unit cb3-recipe-probe Started line in user journal at 21:04:56Z).
```

## Monitoring

```bash
systemctl --user status ayumi-cb3-drain --no-pager
journalctl --user -u ayumi-cb3-drain --no-pager -f
# Per-pass lines: "pass 1 BTCUSD:M5: rpc_bars=… pages=… written=… store_rows=…"
# Final JSON report (stdout) carries per-window projection sha256 per pass.
```

## Exit codes

| code | meaning | action |
|---|---|---|
| 0 | drain complete; both passes ran; empty broker slots honestly reported | verify report + rider sink; done |
| 2 | CLI usage error (argparse) | fix command; unit ends (no loop) |
| 3 | TRANSIENT: single-writer lock held OR broker unavailable OR session down (wire E_NOT_CONNECTED) mid-drain | supervisor restarts with backoff (RestartSec=30); resume-safe — committed writes stay |
| 1 | unexpected internal error | read journal; escalate on-card |

`DRAIN LOCKED: another writer holds <lock> (holder pid=<pid>)` on stderr =
the writer lock was held at start; NOTHING was written. Wait for the
engine/writer to stop (or the holder to die) — the restart policy handles
the retry. Never force-release another process's lock.

## Resume procedure (crash / reaper / restart mid-drain)

1. **Check no drain is already running**: `systemctl --user status ayumi-cb3-drain`;
   if active, do NOT start a second one (the store lock would exit-3 it anyway).
2. **Check the lock is free**: `flock -n <db-path-with-.lock-suffix> true`
   (e.g. `flock -n /home/<user>/projects/Ayumi/data/ayumi_market.lock true`).
   Held → find the holder from the last journal line / `fuser -v <lock>`;
   the runner also prints the holder PID from the pid file (fleet convention;
   the engine writer does not always leave one — absence is honest, not fatal).
3. **Relaunch the SAME command** (same window) — the drain is idempotent:
   `upsert_backfill_bars` overwrites identical (symbol, timeframe, ts) keys,
   never duplicates. Already-filled slots produce **zero delta**; the fresh
   writer-stop gap (bars that appeared between passes) is drained by pass 2
   **by design**.
4. **Verify**: final JSON report per window —
   `passes.1.projection_sha256 == passes.2.projection_sha256` on the second
   full run (`zero_delta_pass2: true`), row counts match the dossier's
   expected slot counts; post-delta row counts go on-card (AC row-count delta).
5. **Rider sink**: JSONL at the `--rider-sink` path (schema below). If the
   drain completed but the sink holds ZERO events, the runner logged a LOUD
   `zero lifecycle events seen` critical — investigate the sink path, but
   the drain result stands (rider never gates).

## Lifecycle-event rider — FROZEN schema v1 (frozen 2026-11-20 pre-implementation)

EMIT-ONLY. Non-blocking. Degrades to noop on ANY emit failure (loud log,
drain continues). A rider defect NEVER gates the deploy; schema churn is a
separate review. Mirrored verbatim in
`tests/unit/test_fetch_trendbars.py` (module header).

One JSON object per line (JSONL, UTF-8, append):

```json
{"v": 1, "event": "drain_lifecycle", "ts": "<ISO-8601 UTC Z>",
 "stage": "start" | "pass_complete" | "complete" | "error",
 "pass": <int|null>, "bars_written": <int|null>,
 "store_rows": <int|null>, "detail": "<str>"}
```

- EXACTLY these keys — no extras, no omissions (nulls where the stage has
  no value); `stage` is exactly the four enum values. Value semantics:
  `bars_written` = upserts EXECUTED in that pass (an idempotent re-pull of
  already-covered slots counts — net-new rows show as the `store_rows`
  delta; zero-delta is proven by the identical projection sha256).
- Sink disabled or degraded → LOUD `zero lifecycle events seen` critical at
  drain end.

## NEVER (hard fences)

- Never restart/stop the bridge or any service from this runbook's tooling
  — the window's restarts are orchestrator-owned.
- Never open a second cTrader session (RULE #1) — the runner is an IPC
  client of THE broker, nothing else.
- Never write the DuckDB store outside `MarketDuckDbWriter`.
- Never run the drain against the live store while the live engine writer
  is running (exit-3 discipline exists for exactly this).
- Never widen the rider's schema, gate behavior, or make the rider
  mandatory for drain success.
