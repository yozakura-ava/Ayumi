# CB3 collector runbook — automatic gap_ledger drain (card 871b72b8)

Deliverable of card 871b72b8. Builder-authored; **deploy is orchestrator-owned**
(builder touches no live services).

## What runs

`scripts/cb3_collector.py` — a supervised daemon carrying `AYUMI_COLLECTOR=1`
(the env contract that names exactly one collector; CB2 retired the in-engine
boot-maintenance drain at `market_duckdb_writer.py:1030`, and no process
carried the marker since — this closes that).

- **Unit:** `deploy/systemd/ayumi-cb3-collector.service` (`Restart=on-failure`,
  ordered after engine + broker, `StartLimitBurst=3`/`600s`).
- **Triggers (both card triggers, one daemon):** starts at boot AFTER the
  engine → boot-maintenance re-point; polls every `--interval-s` (300 s
  default; transient backoff caps at 900 s) → scheduled post-stall drain.
  The collector **consumes gap_ledger** — it never invents writes and never
  records new ledger rows (stall watcher/down transitions ledger; CB3 drains).

## Invariants (absolute)

1. **Single-session rule:** broker access is IPC only —
   `BrokerClient.fetch-trendbars` over the ctrader_broker socket. The
   collector never opens a cTrader session and never touches the broker
   process. Pre-drain `ping` probe; a dead socket/session exits the cycle
   TRANSIENT (3) before any fetch.
2. **Single-writer lock:** the store flock is probed non-destructively
   (O_RDWR, no truncation); while the LiveWriter holds it the collector does
   NOTHING to the store (skipped cycle, daemon backoff). All writes go
   through `MarketDuckDbWriter.upsert_backfill_bars` — native
   `source='backfill'` + `quality_flags={"backfill": true}` tagging
   (monitor-window hygiene: tag-at-write satisfied by the write path).
3. **Exactly-once:** upserts idempotent on (symbol, timeframe,
   timestamp_utc); ledger transitions via `set_gap_status(from_statuses=
   ('pending','partial'))` — covered ranges superseded (Rin L3), terminal
   rows never re-fetch, depth-capped partials re-enter later cycles.

## Exit codes

| code | meaning | behavior |
|---|---|---|
| 0 | cycle complete (drained or honest no-op) | daemon: sleep `--interval-s` |
| 2 | CLI usage error | (argparse) |
| 3 | TRANSIENT: lock held / broker unavailable / session down | daemon: backoff (60→900 s cap), committed writes stay |
| 1 | internal / misconfigured (incl. missing `AYUMI_COLLECTOR=1`) | daemon: log LOUD, keep alive; systemd restarts if fatal |

Per-cycle JSON report goes to stdout (`phase`: noop/skipped/drain/transient,
plus the `GapLedgerDrainer` report: examined/superseded/resolved/partial/
pending). Monitor-window hygiene: windowed consumers must exclude
`source='backfill'` from stall/freshness tripwires (per
backfill-monitor-window-hygiene — verify BEFORE first deploy drain; see
below).

## Post-deploy verification plan (AC4 — orchestrator window)

1. **Preflight (before enable):** confirm the feed watcher / freshness /
   stall monitors tolerate `source='backfill'` rows appearing in history
   windows (tripwires exclude the tag while counts read the full set).
2. **Deploy:** `systemctl daemon-reload && systemctl enable --now
   ayumi-cb3-collector.service`. Confirm process env:
   `tr '\0' '\n' </proc/$(pgrep -f cb3_collector)/environ | grep
   AYUMI_COLLECTOR` → `AYUMI_COLLECTOR=1`.
3. **Smoke (live, harmless):** with the engine running (lock held), the
   journal must show repeated `cycle N: single-writer lock held … no store
   access` skipped cycles — proves the no-contention lane (AC2 live).
4. **Boot re-point drill (maintenance window):** stop engine → within one
   poll interval the collector must acquire the lock, ping the broker, and
   drain any pending rows (journal: `examined/superseded/resolved/…`
   line + stdout JSON `phase=drain`). Restart engine.
5. **Post-stall drain assertion (AC1):** ledger a scratch gap on a `/tmp`
   copy? — NO: exactly-once + row_key discipline means the real assertion
   is on the live ledger: after the next maintenance stall, pending rows
   must reach terminal (resolved/superseded) within
   interval + backoff ≤ ~15 min of the lock freeing. Check:
   `python3 - <<'EOF'` style read-only snapshot copy
   (`writer._copy_database_with_wal` method) then `gap_rows(statuses=
   ('pending','partial'))` — expect empty (or honestly-reported depth-cap
   partials only).
6. **Exactly-once evidence:** two consecutive daemon cycles over the same
   ledger — second cycle must log `phase=noop` (no re-fetches, no store
   delta).
7. **Rollback:** `systemctl disable --now ayumi-cb3-collector.service`.
   The collector is additive; stopping it returns the system to the
   pre-CB3 manual-drain status quo with no store changes.

## Manual one-shot (orchestrator windows)

```bash
AYUMI_COLLECTOR=1 python3 scripts/cb3_collector.py \
  --db data/ayumi_market.duckdb --once
```

`--once` runs exactly one cycle with the same exit-code discipline
(0/3/1) as `drain_trendbars` — safe to retry on 3.
