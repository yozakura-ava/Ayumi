# cTrader connection broker — runbook (CB1 + CB2, cards d124d2b5 / d7776922)

Status: **CB2** adds subscribe-feed (multiplexed bar/tick/positions/order
fanout), send-order routing (fill/reject dispatched back to the submitting
client), positions streaming, and `auth-check` (verified-auth evidence via
the owned session). Consumers migrate to the broker client: the engine
DuckDB bar-writer (`storage/market_duckdb_writer.py`) is now a broker feed
CLIENT; the credential probe's verified auth goes through `auth-check`;
`verify_demo_execution.py` does its 0.01-lot order round-trip via broker IPC.
Card 0fa826ac (2026-11-30): `--account <id>` is REQUIRED (no default — a
naked submit would route to the broker default = PRIMARY/research account);
the proof order carries `account_id` and gets protective SL/TP amended
post-fill (`amend-position`, fixed pips offsets); `--help`/`--dry-run`
submit NOTHING (pre-card the script ignored argv and went straight live).
Usage: `scripts/verify_demo_execution.py --account <id>` (add `--dry-run`
to preview). Exit 8 = protective amend failed (position closed defensively).
NO consumer retains a direct-connect path (grep-enforced in tests).

## Why this exists

Owner 2026-11-17 15:36Z **RULE #1**: ONE cTrader connection on the ENTIRE
SERVER. cTrader allows one session per (app_id, account_id); a second login
silently kills the first (audit §4-7 — the `ALREADY_LOGGED_IN` → exit-3
restart-loop incident class). The broker is the sole owner of the outbound
session; all consumers go through its IPC. **FAIL-CLOSED BY DESIGN**: there
is no direct-connection fallback in consumer code — broker socket absent =
loud hard error everywhere.

RULE #2 (C1): the canonical `.env` at `AYUMI_BROKER_ROOT` (default
`/home/<user>/projects/Ayumi`) is the single credential source; the
broker is its **only process reader**, and refreshes write ONLY through
`TokenLifecycle → CredentialStore.update_tokens`.

## Architecture & concurrency contract

Single **explicit event loop** on one supervisor thread
(`service.run_broker`):

* `BrokerIPCServer.poll(timeout)` — all client sockets multiplexed via
  `selectors`; **no thread-per-client**; per-connection read buffers, 64 KB
  frame cap.
* Timer jobs on the same thread (name → next-deadline): `connect`
  (one-shot, rescheduled by the backoff decision), `watch` (2 s — detects
  silent drops, AC-5 trigger), `token` (300 s — proactive refresh check),
  `positions-push` (5 s — CB2: snapshot push while positions subscribers
  exist).

### CB2 IPC budget changes for streaming (card d7776922)

The single-threaded selectors loop remains intentional and thread-free;
streaming changed the per-turn budget:

* Every connected client gets an integer `client_id` and a BOUNDED outbox
  (256 KB). Event fanout appends pre-encoded frames and arms EVENT_WRITE;
  the same loop flushes. Nothing blocks the loop on a slow client beyond
  one counted `send` per turn (never `sendall` — a partial write would
  corrupt the stream).
* A client exceeding the outbox cap is DROPPED LOUDLY and its
  subscriptions cleared (`hub.drop`) — no silent backlog, no zombie
  subscriptions.
* Event frames are small (<64 KB cap); fanout is O(subscribers) per event.
  **Thread-safety contract (CB2 r2, rin M3 — corrects the earlier false
  claim):** feed-source callbacks (bar/tick/order emitters) run on ADAPTER
  threads and must NOT touch the hub or the IPC selector directly —
  `selectors` register/unregister races with the loop's arm/flush can
  strand outbox frames (silent stall) or drop healthy clients. Emitters
  therefore enqueue closures on a thread-safe `queue.Queue`
  (`BrokerSessionOwner._event_queue`) and the supervisor loop drains it
  every turn (`drain_events()`) BEFORE `ipc.poll` — every hub fanout and
  selector mutation stays on the loop thread. Defense in depth:
  `BrokerIPCServer.broadcast` raises loudly if called off the loop thread.
  Producer-thread fanout WITHOUT the queue hand-off is unsupported.
* Cross-thread edge (unchanged from CB1): `session.connect()` / positions
  reconcile still block the supervisor loop up to ~15-30 s; clients time
  out loudly (2 s) during that window.

Adapter-owned threads (pre-existing patterns, unchanged): the Twisted
reactor daemon thread (`ReactorManager` singleton) and — when a refresh is
in flight — TokenLifecycle's internally serialized call path. The supervisor
thread is the ONLY writer of broker state; adapter threads communicate only
through their thread-safe APIs (`session.send` reactor bridge, fcntl-locked
refresh). No broker-level locks exist because nothing broker-level is shared
across threads.

Cross-thread edge: `session.connect()` / positions reconcile block the
supervisor loop up to ~15-30 s. During that window IPC clients wait in
socket buffers; the client's 2 s timeout fires **loudly** (`E_UNAVAILABLE`)
— a designed loud timeout, never a silent hang. Status calls during a
healthy connected state answer in microseconds.

## IPC API surface (unix stream, newline-delimited JSON)

Socket: `$AYUMI_BROKER_ROOT/data/ctrader-broker.sock` (override
`AYUMI_CTRADER_BROKER_SOCKET`), mode 0660.

Request: `{"v": 1, "id": "corr-1", "method": "status", "params": {}}\n`

| method     | CB | result payload |
|------------|----|----------------|
| `status`   | 1  | `connected`, `session_state`, `account_id`, `host`, `port`, `uptime_s`, `token{expires_at, ttl_s, refresh_count, …}`, `reconnect{attempt, last_error_code, next_retry_in_s, recent_drops…}`, `ipc{requests_served, errors_served, clients_connected}` |
| `positions`| 1  | live `ProtoOAReconcile` open positions (`count`, `positions[]` Decimal-safe strings). Session not operational → **`E_NOT_CONNECTED`** (no stale/fabricated data) |
| `health`   | 1  | `healthy`, `checks{session, token, ownership}`, `connection_manager{market_data, fully_operational}` |
| `ping`     | 1  | `pong: true`, `connected` |
| `subscribe-feed` | 2 | params `channels: [bar\|tick\|positions\|order]`, `symbols: [...]` (empty = all). Requires an OPERATIONAL session (session down → `E_NOT_CONNECTED`, transient — retry later). Request-SHAPE faults (unknown channel, bad symbols, unsupported/unverifiable symbol attach — card 003367a8 verification) → **`E_BAD_REQUEST`** (config-shaped, fix the request; consumers exit 2, never restart-loop). Returns `client_id`, `channels`, `symbols`. The connection becomes a STREAM: server pushes `{"v":1,"event":...,"data":...}` frames |
| `unsubscribe-feed` | 2 | clears this client's subscriptions |
| `send-order` | 2 | params `{symbol, side, type: market, volume_lots, comment}` or `{action: close, position_id, volume_lots}`. NO risk evaluation broker-side (RiskAuthority stays consumer-side pre-submit). Shape faults (missing symbol, non-positive volume, bad side, invalid position_id) → **`E_BAD_REQUEST`**; session down → `E_NOT_CONNECTED`. Returns `{order_id, status, accepted,...}`; fill/reject events are dispatched ONLY to the submitting client, correlated by `order_id` |
| `auth-check` | 2 | verified-auth evidence via THE owned session: real app-auth round-trip when the adapter supports it, else the session's AUTHENTICATED chain state (`mode` label makes the evidence class explicit). `E_NOT_CONNECTED` when down |

Server→client event frames: `{"v": 1, "event": "bar\|tick\|positions\|order", "data": {...}}`. Bar events carry ISO `time`, `period_minutes`, `bar_key` (datetime-safe JSON); tick events carry `symbol/ts/bid/ask`; positions events carry live rows or `{state: disconnected}`; order events carry `order_id/kind: filled\|rejected`.

Errors: envelope `{"ok": false, "error": {"code": "E_…", "message": "…"}}`
with `E_BAD_REQUEST` (malformed frame OR request-shape validation — CB2 r2
rin M1 split), `E_UNKNOWN_METHOD`, `E_NOT_CONNECTED` (session-state only:
retry later), `E_INTERNAL`
(server) or `E_UNAVAILABLE`, `E_PROTOCOL` (client-side).
Protocol version: `v: 1` only.

**Consumer error posture (CB2 r2):** `E_NOT_CONNECTED` = session down →
transient, retry later / exit 3. `E_BAD_REQUEST` = the request itself is
wrong → fix the request / exit 2 (human-required); restarting can never
fix it.

Consumer usage (the ONLY sanctioned path):

```python
from ctrader_broker import BrokerClient, BrokerUnavailableError

client = BrokerClient()
try:
    status = client.status()
except BrokerUnavailableError as exc:
    # broker DOWN → loud failure; no fallback exists (RULE #1)
    raise SystemExit(3) from exc
```

Shell: `python3 -m ctrader_broker.client` is not wired; use
`broker_status_or_die()` (JSON + exit 0, or loud stderr + exit 3).

### CB2 streaming consumer usage

```python
from ctrader_broker import BrokerFeedClient

client = BrokerFeedClient(
    on_event=lambda kind, data: ...,
    on_disconnect=lambda reason: ...,   # LOUD: broker gone
    on_reconnect=lambda result: ...,    # auto re-subscribed, fresh
)
client.subscribe(["bar", "tick"], ["XAUUSD"])
ack = client.send_order({"symbol": "XAUUSD", "side": "buy",
                         "type": "market", "volume_lots": 0.01})
# fill/reject arrives as an "order" event on THIS client only
```

Recovery contract (AC-5): broker death → `on_disconnect` fires LOUD, the
client auto-reconnects and RE-SUBSCRIBES (the broker cleared the dead
client's subscriptions at drop time — recovery is clean, no zombies).
Idle (recv timeout) is NOT a disconnect — weekend silence does not churn
connections.

## systemd ops

> ⚠️ **CUTOVER WARNING (RULE #1 conflict, 2026-11-17):** `ayumi-engine.service`
> is LIVE on this host and holds the outbound cTrader session today (market
> bar writer, direct dial to demo.ctraderapi.com:5035). Starting the broker
> unit WITHOUT retiring the engine's session first means TWO logins on one
> (app_id, account_id) slot — the second silently evicts the first (audit
> §4-7 incident class; live bar collection would die). Cutover order:
> ① confirm CB2/C3 plan for the engine's feed path, ② `systemctl --user stop
> ayumi-engine`, ③ `systemctl --user enable --now ayumi-ctrader-broker`, ④
> verify `broker_status_or_die()` status shows connected. Owner-gated step —
> coordinate with Owner/operator; do not improvise.

```
systemctl --user daemon-reload
systemctl --user enable --now ayumi-ctrader-broker
systemctl --user status ayumi-ctrader-broker
journalctl --user -u ayumi-ctrader-broker -f
```

Unit: `deploy/systemd/ayumi-ctrader-broker.service` (user unit, pinned to
the canonical root; build lanes must not repoint AYUMI_BROKER_ROOT).

### Exit contract

| code | meaning | systemd behaviour |
|------|---------|-------------------|
| 0    | clean stop (SIGTERM) | — |
| 2    | human-required: ownership conflict, TIER_3B auth/system halt, sustained token-refresh failure | `RestartPreventExitStatus=2` keeps the unit DOWN — page a human, never restart-loop |
| 3    | internal crash / startup failure | `Restart=on-failure`, 5 s delay |

Transient network drops do **not** exit the process: `ReconnectStrategy`
retries in-process with decorrelated jitter (1 s → 60 s cap; TIER_3B
`AUTH_EXPIRED` / `NOT_LOGGED_IN` / `TOKEN_INVALIDATED` / `ACCOUNT_DISABLED`
halts loud with exit 2 per the error-tier table).

## Token refresh (AC-4)

* TTL 30 d, refresh gate fires when < 5 d remain (`TokenLifecycle.REFRESH_BUFFER`).
* Supervisor `token` job (5 min cadence) calls `ensure_valid()`; refreshes
  serialize on `data/.token_refresh.lock` (fcntl; `AYUMI_TOKEN_LOCK_FILE`
  pinned by `BrokerConfig.apply_process_env()`), shared with the credential probe.
* On success: new tokens + computed `expires_at` written back to the
  canonical `.env` (atomic, 0600, `.env.token_backup` first). Nothing else
  in the broker reads/writes credential material.
* Permanent OAuth failure (HTTP 400 invalid grant) or 5 consecutive
  retryable failures → loud exit 2.

## Single-session enforcement (AC-2, defense in depth)

1. **Ownership flock** `data/ctrader-broker.pid` — exactly one broker/owner
   process server-wide; second `acquire()` raises `BrokerOwnershipError`
   (exit 2). Kernel releases it on process death; no stale-block problem.
2. **In-process invariant** — `ConnectionManager.register_market_client`
   raises `SharedConnectionError` on a second registration.
3. **No consumer fallback** — `ctrader_broker/client.py` imports only
   protocol/errors/config (AST-enforced in tests); the adapter stack is
   importable only inside `session_owner.py` / `service.py`.

## Troubleshooting

* **Consumer sees `BrokerUnavailableError` / exit 3** — broker down. Check
  `systemctl --user status ayumi-ctrader-broker` and the journal. Fix the
  broker; do NOT (and cannot) connect directly.
* **Exit 2 with "session ownership REFUSED"** — another owner holds
  `data/ctrader-broker.pid` (second broker, or a rogue engine path). Find
  the holder pid from the error, stop it, restart the unit.
* **`CH_…AUTH…` / exit 2 after credential change** — token refresh hit a
  permanent failure; run the credential probe (C1 runbook) / re-auth (C2).
* **Stale socket file after a crash** — safe: dead-listener sockets are
  detected and replaced at start; a *live* listener makes startup refuse
  loudly instead of shadowing.
* **Weekend/market-closed idle** — TCP may drop and reconnect via backoff;
  `status.reconnect.recent_drops` shows the history. This is the designed
  AC-5 path, not an incident. Feed clients treat recv timeouts as IDLE and
  stay subscribed.
* **CB2 restart drill** — stop/start the broker unit: feed clients log a
  CRITICAL disconnect, then a RECOVERED line with a fresh `client_id`;
  `status.feed.subscribers` returns to the expected count (no zombies).
  Bars stall only for the outage window; the gap ledger catches up on
  resume (writer continuity detection).
* **`status.feed.subscribers` vs `ipc.clients_connected`** — the latter
  includes the short-lived status requester itself; use the former for
  zombie checks.
* **Symbol-attach verification (card 003367a8, CB2 r2)** — two layers:
  ① broker-side: `subscribe-feed` verifies every requested symbol against
  the wired feed source's live subscription set; unsupported or
  unverifiable symbols refuse LOUD (`E_BAD_REQUEST`). With no feed source
  wired (production until CB3), layer ① is unavailable and the broker
  logs a loud warning; ② writer-side attach-stall guard: an acknowledged
  subscription that produces NO feed event within
  `--feed-stall-seconds` (default 1800, 0 disables) exits **2** — a
  likely-unsupported symbol must page a human, never silently write zero
  bars. The guard disarms permanently after the first event (mid-run
  stalls are the disconnect/outage budget's domain, so market-closed
  weekends do not false-positive after attach is proven).
* **CB3 gate:** re-pointing the engine feed requires wiring the feed
  source AND keeping both attach-verification layers green; producer
  threads must feed the hub ONLY via the session owner's event queue
  (`drain_events`), never `broadcast` directly.

## Credential refresh writer — RULE #2 drift guard (card ed5b52d8, 2026-11-18)

The engine token-refresh writer (`CredentialStore.update_tokens`) must
never emit `CTRADER_OPENAPI_*` into the runtime `.env`. Following the
2026-11-17 drift recurrence (a long-lived engine that booted in legacy
bootstrap mode kept writing refreshes into `.env` after C1 scrubbed it
and created `data/.credentials`):

* **Write-time re-resolution:** every refresh re-resolves the backing
  store (`_resolve_source`); the load-time legacy verdict is never
  trusted for writes. If the canonical store appeared since boot, the
  refresh writes to the store; if `.env` keys re-appear alongside the
  store, the refresh fails loudly (dual-source RuntimeError).
* **Legacy writer belt-and-braces:** the pre-migration `.env` writer
  hard-refuses (`RuntimeError`) if `data/.credentials` exists.
* **Boot-time guard:** the engine runners (`run_paper_engine.py`,
  `run_wave5_paper_demo.py`) fail-closed (exit 2) on any legacy
  `CTRADER_*` entries in `.env` — do not relax these gates. If the
  engine logs `FATAL: legacy CTRADER_* entries in .env`, scrub the
  entries and re-verify `data/.credentials` before restarting.
* **Regression tests:** `tests/integration/test_credential_store.py`
  (drift-guard section) simulate the refresh-after-migration scenario
  and assert `.env` stays byte-identical.

## Feed health verification (added 2026-11-25 — incident beaea2e7 lesson)

Bars are **OPEN-labeled**: an M5 bar labeled 17:45 spans 17:45:00–17:49:59 and **closes at 17:50:00**. A healthy stream lands each bar at close+~12s. Receiving the "17:45 bar" at 17:50:12 is ON TIME, not late.

**Ground truth (check this before trusting any feed monitor):**
```
# copy db+wal to /tmp (live db is single-writer locked), then:
SELECT timestamp_utc, updated_at FROM bars
WHERE symbol='EURUSD' AND timeframe='M5'
ORDER BY timestamp_utc DESC LIMIT 5;
# healthy: updated_at - timestamp_utc ≈ period + 12s (≈312s for M5)
```
- LiveWriter `gaps=` counter frozen = no missing bars; growing = real gaps accumulating.
- LiveWriter `freshness_s` measures (now − OPEN label) — a healthy M5 feed sawtooths **300–605s** by that metric. Any consumer MUST subtract the period before thresholding (time-since-close = freshness_s − 300 for M5). The workspace helper `scripts/ops/ayumi_broker_feed_state.py` does this correctly since 2026-11-25.
- Full postmortem: `data/reports/incident-beaea2e7-postmortem-2026-11-25.md`.

## FTMO validation account ACCT_SLOT_C — live wiring state (card 25030c8e, 2026-11-27)

> **Identity note (card 1d6cd25b, 2026-11-27):** grant forensics resolved that
> **ACCT_SLOT_C is the FTMO login**; the cTrader **ctidTraderAccountId is
> ACCT_SLOT_B**. This section narrates the card 25030c8e era and keeps the
> original login id as written; every CURRENT/live-wiring reference in this
> runbook (dual-account operation below, verification steps, held-id lists)
> keys on **ACCT_SLOT_B** — the id the daemon holds and the credential store
> carries.

Owner ruling 2026-11-27 13:45Z provisioned FTMO validation account **ACCT_SLOT_C**
on the EXISTING cTrader connection (shared with ACCT_SLOT_A). This section is the
ground truth for what the daemon can and cannot do with it, and the ONLY
sanctioned way a live validation run may dial.

### Daemon capability finding — ONE account at boot

* `src/forex_bot/ctrader_broker/service.py:79-97` (`build_components`): the
  daemon composes exactly one session at boot — `account_id =
  store.get().account_id` is read once from the canonical store and fixed;
  there is no switch-account path.
* The canonical store itself is single-record
  (`src/forex_bot/adapters/ctrader/credential_store.py:73-78`): one frozen
  `Credentials` snapshot (client_id / client_secret / access_token /
  refresh_token / account_id / trader_login). Writing a second account means
  REPLACING the first — by design.
* The IPC method table has no account-switch method (status / positions /
  health / ping / subscribe-feed / unsubscribe-feed / send-order /
  auth-check). The broker cannot host two accounts or hop between them.

Consequence: a live run against ACCT_SLOT_C and the daemon's owned session for
ACCT_SLOT_A are mutually exclusive (CB1 RULE #1 — one cTrader connection
server-wide, one session per (app_id, account_id), broker sole owner). The
validation script's RULE #1 gate (`scripts/ftmo_broker_validation.py
_rule1_gate`) refuses with exit 2 whenever the daemon answers status.

### Supervised cutover window — shape A (the ONLY sanctioned live path today)

Direct-dial window: the validation script becomes the temporary sole cTrader
session.

1. Stop the engine, then STOP the broker daemon entirely. The RULE #1 guard
   passes only when the daemon is fully down (socket absent / connection
   refused → the guard treats it as the window case and proceeds).
2. Point the FTMO store at the validation account
   (`data/.credentials.ftmo`, 0600, KEY=value lines — see the store contract
   in `scripts/ftmo_broker_validation.py::load_ftmo_credentials`).
3. Run the validation direct-dial, e.g.
   `python3 scripts/ftmo_broker_validation.py --orders 100 --pairs EURUSD,GBPUSD,USDJPY`.
4. Revert the store to the original ACCT_SLOT_A credentials, restart the broker
   daemon, then verify: broker `status` reports account_id ACCT_SLOT_A and the
   engine feed-health recovers (see "Feed health verification" above).

**Token-refresh caution inside shape A:** the daemon's token-refresh timer is
inactive while it is stopped. Keep the window strictly bounded — do not let
the access token's remaining TTL run out mid-run, and revert + restart
promptly after the run.

**Crypto pairs:** window-run `--pairs` includes `BTCUSD,ETHUSD` per owner GO
2026-11-27.

### Cutover window shape B (future correct path — NOT available today)

The broker daemon itself is switched to ACCT_SLOT_C and the validation run is
routed through broker IPC `send-order` instead of a direct dial — no session
contention, no daemon downtime. This requires C5-class seam wiring and is
out of card 25030c8e's scope.

**Update, card 0f35965c (2026-11-27):** the FEED-side half of that seam
requirement has landed — `OpenApiSpotFeed` now carries `get_last_price`
(bid/ask/timestamp from the tick cache) and `send_market_order` (consumer-
side gated market order: 0.01-lot micro cap per CB2 posture, injected
`RiskAuthority` evaluated pre-submit, delegation to the sanctioned
`send_order` surface, fill/reject journaled on the feed). The validation
script's seam preflight (`validate_live_seams`) therefore PASSES and the
shape-A direct-dial window run is no longer refused at preflight. Shape B
itself (validation routed through broker IPC `send-order`) remains future
work.

## Dual-account operation (card adeb77e3, 2026-11-27)

The daemon now holds ONE SESSION PER ACCOUNT, concurrently, in ONE process:
**ACCT_SLOT_A** (primary, research roster) + **ACCT_SLOT_B** (FTMO validation;
ctidTraderAccountId of login ACCT_SLOT_C — see the identity note under the card
25030c8e section above), each
with its own session object, `ConnectionManager`, `ReconnectStrategy`,
`TokenLifecycle` + credential store, `SessionFeedSource`, and event queue —
all driven by the same supervisor loop (min-deadline, one IPC poll).

### Protocol finding — why per-account sessions, not in-session switching

cTrader Open API evidence (official docs fetched 2026-11-27T14:48Z):

* OAuth tokens are issued **per authorization**;
  `ProtoOAGetAccountListByAccessTokenRes` returns repeated
  `ctidTraderAccountId` — one grant may name several accounts.
* Auth is two-step PER CONNECTION: `ProtoOAApplicationAuthReq` (app, once)
  then `ProtoOAAccountAuthReq(ctidTraderAccountId, accessToken)` **per
  account**; official guidance is "for each user, open one connection per
  environment".
* The SAME account authed on a second session **silently evicts the first**
  (local audit `docs/audits/ctrader-readiness-2026-11-17.md` §4-7 — the
  ALREADY_LOGGED_IN incident class).

Consequence (design basis): independent per-account TCP sessions — each
app-auth + account-auth on exactly one session — are the sanctioned dual
shape. In-session multi-account auth would require reworking the
single-account adapter stack and is NOT attempted. RULE #1 evolves from
"one connection server-wide" to "one session PER ACCOUNT, broker sole
owner": same-account contention stays fail-closed (duplicate `account_id`
across stores = loud boot refusal, exit 2), distinct accounts may live
concurrently.

### Dual bring-up

1. Provision the second store (once): `data/.credentials.ftmo` (0600,
   `FTMO_CTRADER_*` KEY=value lines — contract in
   `scripts/ftmo_broker_validation.py::load_ftmo_credentials`; the broker
   parses the SAME contract via
   `ctrader_broker.config.parse_account_store_file`).
2. Configure extra stores:
   `systemctl --user set-environment AYUMI_CTRADER_ACCOUNT_STORES=.credentials.ftmo`
   (comma/colon-separated store FILENAMES under `data/`; unset = today's
   single-account daemon). Drop-in additions (e.g. an
   `Environment=` line in the unit's drop-in) are an operator call — the
   env var is the config surface.
3. `systemctl --user restart ayumi-ctrader-broker`.
4. Verify BOTH accounts connected: broker IPC `status` →
   `accounts_held == [ACCT_SLOT_B, ACCT_SLOT_A]` (sorted numerically) and
   `accounts["<id>"].connected == true` for both; legacy top-level fields
   keep mirroring the PRIMARY account (ACCT_SLOT_A) so
   `demo_roster_status` / `broker_status_or_die` stay truthful unchanged.

IPC notes: every method except `ping` accepts optional `params.account_id`
(default primary; unknown id → `E_BAD_REQUEST` naming held ids);
`status`/`health` always return the aggregate; event frames carry additive
`account_id`; `subscribe-feed` binds to one account's stream (default
primary); order routes are keyed `(account_id, order_id)` — per-account
ProtoOA order ids CAN collide.

### Rollback to single-account (config drop)

Unset the env var and restart — no code rollback:

```
systemctl --user unset-environment AYUMI_CTRADER_ACCOUNT_STORES
systemctl --user restart ayumi-ctrader-broker
```

Result: primary-only composition, legacy IPC dispatcher restored.
Precision (rin r1 L1): the legacy request/response surface is FIELD-LEVEL
identical to pre-adeb77e3 — every legacy key keeps its name, type, and
semantics. Single-account payloads additionally carry additive
`role`/`halted`/`halted_reason` keys, and event frames the additive
`account_id` key — additive keys that legacy JSON consumers ignore.
Verify: `status` has no `accounts`/`accounts_held` keys and reports
`account_id` ACCT_SLOT_A.

### Positions-safe deploy preflight (before ANY restart)

Open positions do NOT survive a restart gracefully mid-flight — the
supervisor disconnects all sessions on SIGTERM and rebuilds on boot.
Before ANY broker restart (dual bring-up OR rollback):

1. Check broker IPC `positions` for EVERY held account BEFORE the restart.
   Get the held ids from `BrokerClient().status()["accounts_held"]`
   (single-account daemon: the primary ACCT_SLOT_A; dual: ACCT_SLOT_A AND
   ACCT_SLOT_B). For EACH held id run `BrokerClient().positions(account_id=<id>)`
   and check `["count"]` — refuse/escalate when NONZERO on ANY held
   account: a restart tears down the SECONDARY session exactly like the
   primary, so an open position on either account would be dropped
   mid-flight (rin r1 L2).
2. Open positions must be drained (approved) first, per position, via the
   IPC-only script `scripts/close_broker_position.py` — it closes through
   the daemon's broker IPC (the same read path as `positions`, so volumes
   and symbols it sees are the snapshot's).
   NOT the drain tool: `scripts/close_all_demo_positions.py` opens a DIRECT
   cTrader session (bypasses the daemon's IPC) — never use it for this
   procedure; it is legacy/demo tooling only.
3. Only then restart, and re-verify: positions served again, both accounts
   `connected` (dual) / primary connected (rollback).

**Shared-grant caution:** if two stores carry an IDENTICAL access token,
the daemon logs a loud boot WARNING — one OAuth grant backing two sessions
means the next rotation by either account evicts the sibling. Separate the
grants before relying on dual-account uptime.

## Roster-side per-account routing (card 3ebc5f12, 2026-11-30)

The BROKER routes per account (above), but the roster must also ASK for
its account — otherwise subscribe-feed and every order route hit the
broker default = primary. Card 3ebc5f12 wires that client side:

* `ForwardTestConfig.account` (roster yaml `account:` key, slot alias
  `ACCT_SLOT_*` or numeric id; env fallback `AYUMI_ROSTER_ACCOUNT`)
  resolves to a numeric id and is passed into `BrokerSpotFeed`.
* `BrokerSpotFeed` sends `params.account_id` on subscribe-feed, every
  `new_order`, and its positions sweep.
* Fail-closed binding guard (pre-subscribe): the feed requests `status`
  via a ONE-SHOT `ctrader_broker.client.BrokerClient` on the same socket
  path (card 62a741f3, 2026-11-30: the feed client does not connect its
  socket until subscribe, so the guard must own its own connection —
  probing the feed client pre-subscribe failed loud with
  `broker feed client not connected` on every roster with a configured
  account) and refuses to start (loud CRITICAL, `start() False` → runner exits 2,
  restart-prevented) unless the configured id is in `accounts_held` AND
  `connected == true`. NO primary fallback, ever. Slot alias that cannot
  resolve (missing gitignored `config/engines/<slot>/account.local.yaml`)
  also fails closed before any connection.
* Boot race (cbab32c7 fold): bounded subscribe retry 6 × 5 s inside the
  feed; templated unit `deploy/systemd/ayumi-demo-roster@.service`
  (SHIPPED IN-REPO, NOT installed) adds `Requires=/After=
  ayumi-ctrader-broker.service` plus a bounded 30 s socket-wait
  `ExecStartPre`. Enable with `systemctl --user enable --now
  ayumi-demo-roster@slot-b` ONLY in the owner-present deploy window.
* Status surface: `scripts/demo_roster_status.py --account slot-b`
  reads `config/engines/slot-b/demo-roster.yaml` and unit
  `ayumi-demo-roster@slot-b`. No flag = slot-a / `ayumi-demo-roster`,
  byte-identical to before.

### Session pid lock (card f0bc9db9, 2026-11-30)

The runner's session lock is PER ACCOUNT (ADR-1, card A1/4aca247b):
`data/wave5_demo_paper_<resolved_account>.pid` derived from the config's
`account:` slot alias (resolved via the gitignored local config), acquired
before any credential/transport work. A second, different-account roster
acquires its own path and coexists; a SAME-account duplicate is refused
(exit 1). Legacy mode (`--legacy`) keeps the historical fixed
`data/wave5_demo_paper.pid`. Operator escape hatch: `AYUMI_ROSTER_LOCK`
overrides the derived path (relative paths anchor at the canonical root);
logged loudly when set. Deploy note: the PRIMARY roster keeps holding the
legacy fixed path until its next restart — no primary restart is needed
or wanted when bringing up the second roster; just overlay the runner
file. Same-account duplicate start still refuses.

Deploy sequence stays: positions gate on BOTH accounts → broker restart
with the env var set → `accounts_held` shows both, both `connected` →
start the second roster → verify per-account positions → one tiny
validation-account trade as proof.

### Roster account wiring is MANDATORY under broker transport (card 4ae2b460, 2026-11-30)

Found LIVE 19:58Z: the second roster subscribed `account_id=None` and would
have routed every order to the broker DEFAULT (= PRIMARY/research account)
because the runner built `ForwardTestConfig(...)` without `account=`. Fixed
on three layers:

1. **Runner**: passes the roster yaml's `account:` (or `account_id:`) into
   `ForwardTestConfig` verbatim (numeric id or `ACCT_SLOT_*` alias; the
   engine resolves aliases fail-closed).
2. **Engine (fail-closed)**: with `broker_feed=True` and NO account
   configured anywhere (`ForwardTestConfig.account` AND
   `AYUMI_ROSTER_ACCOUNT` both empty), startup REFUSES — loud critical,
   `start()` False, no primary fallback. The binding-active guard log now
   names the bound account id.
3. **Unit template**: `deploy/systemd/ayumi-demo-roster@.service` sets
   `Environment=AYUMI_ROSTER_ACCOUNT=%i` (defence in depth). Numeric-id
   deployments set the REAL id via a host drop-in instead:
   `~/.config/systemd/user/<unit>.service.d/50-account.conf` with
   `Environment=AYUMI_ROSTER_ACCOUNT=<numeric id>` (mask ids in tickets).

Deploy consequence: the PRIMARY roster unit MUST carry its own account
(drop-in) before running merged code — under broker transport, account-less
startup is now a refusal, never a silent primary fallback. Verify after any
roster (re)start via the subscribe log line: it must show
`account_id=<that roster's id>`, never `None`, plus the
`roster account binding active ... account <id>` guard line.

## Kill switch per-roster arming + trip behaviour (card d3bf8456)

Owner ruling 2026-12-03 22:26Z: slot B (FTMO validation, ACCT_SLOT_B) runs
with the kill switch ARMED; slot A (research) stays SUPPRESSED. Arming is a
roster yaml decision — no code or service change:

```yaml
kill_switch_enforce: true
kill_switch_state_dir: /absolute/per-roster/state/dir   # REQUIRED when enforce=true
```

- Default is `kill_switch_enforce: false` = the historic behavior (all
  activations suppressed no-ops, Owner directive Jun 27 class default).
  A missing key NEVER means armed.
- `kill_switch_state_dir` must be ABSOLUTE and unique per roster (the
  runner fails closed at startup otherwise). Historic default
  `data/kill_switches` (kill_switch.py DEFAULT_STATE_DIR) is relative and
  shared — enforcing rosters must not use it. Non-enforcing rosters
  without the key keep the legacy dir (migration note: introduce the
  absolute dir at the same deploy that sets `enforce: true`).
- Startup log per roster:
  `STARTUP: Kill switch ARMED (roster kill_switch_enforce=true, state_dir=<dir>)`
  or `STARTUP: Kill switch SUPPRESSED (roster kill_switch_enforce unset/false — activations are suppressed no-ops)`.

### What an ARMED trip actually does (current code — documented, NOT changed)

Triggers (risk_guard.py, `activate_global_kill`): the DAILY LOSS limit
breach (`ftmo_daily_loss_limit`) and the TOTAL DRAWDOWN breach
(`ftmo_total_drawdown`). Limit values (sourced from
`src/forex_bot/risk/ftmo_params.py`): daily `FTMO_DAILY_DD_LIMIT_PCT =
0.03` (FTMO 1-Step 3%); total `FTMO_TOTAL_DD_LIMIT_PCT = 0.10` (10%).
No trades-per-day kill switch trip exists (max_trades_per_day lives in
FTMOConfig, not the kill-switch path).

On trip:
1. **New entries are BLOCKED.** `ExecutionPermissionPolicy.can_send_order()`
   (and every other broker-mutating gate) checks
   `KillSwitchManager.is_active()` and returns
   `kill_switch_active:kill:<op>` — DENY.
2. **Closes are RECORDED, NOT SENT.** `activate_global_kill(...,
   close_positions=True)` sets `positions_closed=False` ("still need to
   close") and writes that intent to `global.state` + `history.jsonl`,
   but NO code closes open positions and nothing calls
   `record_positions_closed`. Open positions stay open until the operator
   closes them manually (then `record_positions_closed` can be called to
   complete the record).
3. **The eval loop is NOT halted.** Bars keep building, strategies keep
   evaluating; only order emission is denied.
4. Daily loss auto-unblocks at UTC midnight in the RISK GUARD
   (circuit-breaker `_blocked_until`); the kill switch `global.state`
   itself stays active until explicitly reset (operator action).

**Daily-loss basis (deferred Craig decision q6 — document only):**
risk_guard computes daily loss as REALIZED BALANCE vs a fixed start
(`(daily_start_balance - current_balance) / starting_balance`,
risk_guard.py ~:373-379), NOT FTMO's equity-based intraday rule — floating
losses are not counted until realized, so the trip can land LATER than
FTMO's own equity check. Do not rely on the kill switch as the FTMO
compliance boundary; it is a backstop.

### Construction-site consistency (council requirement)

The roster decision must reach every `KillSwitchManager` construction
site — engine (forward_test_engine.py), PaperTrader (paper_trader.py),
and the RiskGuard fallback (risk_guard.py, used only when no manager was
injected). `grep -rn "KillSwitchManager(" src/` must show no bare
default construction on live paths.
