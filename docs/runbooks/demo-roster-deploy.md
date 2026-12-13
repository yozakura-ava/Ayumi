# demo-roster-deploy — ayumi-demo-roster.service (card 5f367c7c)

> **2026-12-01 update (deploy flip, card 86a4184e / PRs #30/#32):** the
> service checkout is now `/home/ava-agent/services/ayumi-engine`, a direct
> clone of `origin/main` — deploy = fetch + `--ff-only` + roster restart
> (see `docs/runbooks/ayumi-engine-service.md`). The pre-flip
> worktree fast-forward path below is historical. Both rosters
> are LIVE as of 2026-12-01 (@468***02 / @4973***6); the 2026-11-18
> credential-gate block below is RESOLVED (bindings verified). Live rosters
> still run pre-PartB code until the Wed 2026-12-02 deploy window lands the
> `e60dda8c` lineage.

User-scope systemd service (`systemctl --user`) running
`src/forex_bot/run_wave5_paper_demo.py` WITHOUT `--dry-run`: REAL order
execution on the cTrader DEMO account ACCT_SLOT_A (owner directive
2026-11-02). Wednesday roster: 10 paper-gate qualifiers (5 kz-adx +
5 dc-rsi; USDJPY/GBPUSD/EURUSD @ M5) with auto-enable cap=10 (owner
ruling 2026-11-17T17:15Z). NOT via cpu_guard.

## What runs

| | |
|---|---|
| Unit | `deploy/systemd/ayumi-demo-roster.service` (user scope) |
| Checkout | `/home/ava-agent/services/ayumi-engine` = `origin/main` (clone-swap flip 2026-12-01; pre-flip: a dev worktree ff'd to merged main) |
| Entry | `python -m run_wave5_paper_demo --config /home/<user>/projects/Ayumi/config/engines/slot-a/demo-roster.yaml` (PYTHONPATH=`<repo>/src/forex_bot:<repo>/src`) |
| Roster config | `config/engines/slot-a/demo-roster.yaml` (schema `demo_roster_v1`; cap, transport, params all owner-adjustable there) |
| Credentials | canonical store `/home/<user>/projects/Ayumi/data/.credentials` via `AYUMI_BROKER_ROOT` (RULE #2, card a5f8db22/C1); no secrets in the unit |
| Session lock | `<root>/data/wave5_demo_paper.pid` (pid_guard flock — duplicate start REFUSED, exit 1) |
| Host pin | `demo.ctraderapi.com:5035` only — hardcoded; a non-demo host in config fails closed (exit 2) |
| Logs | journald only — `journalctl --user -u ayumi-demo-roster` |

## PRE-FLIGHT (all must pass BEFORE enable)

1. **Merged + service tree fast-forwarded**: card merged to main; then
   `cd /home/<user>/services/ayumi-engine && git fetch &&
   git checkout main && git pull --ff-only` (or the owner's deploy
   runbook equivalent). The unit's WorkingDirectory points there.
2. **Roster config present** at the canonical path:
   `test -f /home/<user>/projects/Ayumi/config/engines/slot-a/demo-roster.yaml`
3. **RULE #2 credential gate CLEAN — CURRENTLY BLOCKED (2026-11-18):**
   the canonical `.env` carries non-empty
   `CTRADER_OPENAPI_ACCESS_TOKEN/_REFRESH_TOKEN/_TOKEN_EXPIRES_AT`
   (written by the live engine's token refresh). The runner AND the
   credential probe fail closed on this (`status=legacy_env_credentials`,
   exit 2). The store itself is healthy (probe: account ACCT_SLOT_A, token
   ok 30d). **Owner decision required** (out of C3 scope): scrub the
   engine-refreshed `.env` keys, or migrate the engine refresh path to
   the store (follow-up card). Until resolved the unit will stay DOWN
   with exit 2 (RestartPreventExitStatus — no restart loop, page-human
   semantics). Per-condition restart/feed-loss truth table:
   `deploy/systemd/README-ayumi-engine.md`, "Restart / feed-loss truth
   table" (card c321d014). Check: `PYTHONPATH=<repo>/src/forex_bot:<repo>/src
   python scripts/ctrader_credential_probe.py --no-refresh` → exit 0.
4. **Transport state matches intent**: pre-cutover the roster config
   carries `transport: direct` and `<root>/data/ctrader-broker.sock`
   must NOT exist; post-cutover it must (see §Transport flip below).
5. **Deploy window coordination (owner)**: the engine bar writer
   (ayumi-engine.service) holds its own demo session; the runner's
   direct path is a second demo client until CB1 cutover. Historical
   precedent: the proven 2026-11-02 demo runner ran alongside it. The
   live start is the owner-coordinated deploy step — never blind-start
   alongside a broker cutover (see ctrader-broker-runbook §coexistence).

## Install

```bash
cp deploy/systemd/ayumi-demo-roster.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ayumi-demo-roster
```

## AC verification (after start)

* **AC1 connect + roster running**:
  `journalctl --user -u ayumi-demo-roster -n 100` shows the staged lines
  (`staged: <candidate_id> [demo-roster]` ×10), the connect, and
  `wave-5 DEMO paper engine running: 10 strategies, symbols=['USDJPY',
  'GBPUSD', 'EURUSD'], bar=M5, host=demo.ctraderapi.com`.
* **AC2 flat-at-start**: engine pre-flight reconciles open broker
  positions and seeds risk; journal shows the reconcile with zero
  inherited positions. Cross-check: broker `positions` (post-cutover) or
  cTrader portal shows no unexpected carries. Any inherited position is
  an owner-visible anomaly — the engine counts it into risk gates rather
  than silently trading on top.
* **AC3 duplicate start REFUSED**:
  `PYTHONPATH=<repo>/src/forex_bot:<repo>/src python -m run_wave5_paper_demo
  --dry-run` while the unit runs → exit 1 +
  `Another forward test process is running (PID …). Refusing to start.`
  (`systemctl --user start` on the active unit is a systemd no-op — the
  real duplicate path is a manual second process, which the lock refuses.)
* **AC4 kill-switch path**: engine logs
  `STARTUP: Kill switch CLEAR — enforcement active` (or `ACTIVE — orders
  will be BLOCKED` if globally killed; fail-safe default). Kill path:
  write the global kill state under `<root>/data/kill_switches/` (per
  KillSwitchManager) → order placement blocks; journal shows blocked
  executions. Restore by clearing state per the kill-switch runbook.
* **AC5 NO live host**: `grep -rn "live.ctraderapi\|openapi.ctraderapi"
  src/forex_bot/run_wave5_paper_demo.py config/engines/slot-a/demo-roster.yaml`
  → no hits; the only endpoint constant is `DEMO_HOST =
  "demo.ctraderapi.com"` and `_load_roster_config` fails closed on any
  other `openapi_host`. Outbound: `demo.ctraderapi.com:5035` only.

## Restart preflight (REQUIRED before any stop/restart — card ff44d3b8)

Before any `systemctl --user stop/restart` of an `ayumi-demo-roster*.service`
unit, run the preflight guard. A FAIL exits non-zero and the `&&` chain never
stops a healthy roster (2026-12-04 incident: slot A was stopped, the restart
then failed closed on a missing `data/.credentials` — ~6 min downtime):

```bash
scripts/roster_restart_preflight.py \
  && systemctl --user restart ayumi-demo-roster.service
```

* The config path is read from the unit's `ExecStart --config` (slot A
  resolves to `config/engines/slot-a/demo-roster.yaml` in the live tree);
  override with `--config PATH` or point `--live-tree PATH` at a different
  tree. `--unit` selects a different roster unit.
* Checks (read-only, HR55: never prints credential values or key names
  beyond the four public field names): `data/.credentials` exists/regular,
  parses (version 1), has non-empty client_id/client_secret/access_token/
  account_id; no legacy non-empty `CTRADER_OPENAPI_*` in `.env` (engine
  RULE #2 gate); roster config exists + parses; unit state reported
  (inactive ⇒ a start is a recovery, not a restart).
* Exit `0` PASS only; `1` FAIL (failed check names printed); `2` systemd
  query error. Tests: `tests/unit/test_roster_restart_preflight.py`.

## Transport flip (at the CB1 cutover window — OWNER step)

Edit `config/engines/slot-a/demo-roster.yaml`:

```yaml
transport: broker
broker_socket: /home/<user>/projects/Ayumi/data/ctrader-broker.sock
```

(or export `AYUMI_CTRADER_BROKER_SOCKET` in the unit), then
`systemctl --user restart ayumi-demo-roster`. Semantics (fail loud, NO
silent fallback — verified by tests/unit/test_demo_roster_entry.py):

* broker selected before the engine broker-feed glue lands → exit 2
  (the engine still owns its own OpenApiSpotFeed session pre-glue).
* direct selected after cutover (socket configured/present) → exit 2.

Both directions are human-required (exit 2, unit stays down) — a human
flips the state deliberately, never a silent downgrade.

## Exit contract

* `0` clean stop (SIGTERM → `engine.stop()`; journal `engine stopped`)
* `1` duplicate-start refused (pid_guard; also no-restart — listed in
  `RestartPreventExitStatus=2 1`: the lock is held by a live process,
  so retry loops are noise, not recovery)
* `2` human-required — credentials (RULE #2 gate), roster config,
  transport violation → `RestartPreventExitStatus=2 1`, unit stays DOWN
* `3` transient feed class / `*` unexpected → auto-restart
  (`RestartSec=10s`, StartLimit disabled for weekend-idle cycles, same
  rationale as ayumi-engine.service)

## Rollback

```bash
systemctl --user disable --now ayumi-demo-roster
rm ~/.config/systemd/user/ayumi-demo-roster.service
systemctl --user daemon-reload
```

The runner's `--legacy` flag restores the exact pre-card XAUUSD M15
staged-config behavior if a manual legacy run is ever needed.

## Second roster instance — FTMO ACCT_SLOT_B (card 69019cc2 / A3, docs-only 2026-11-29)

A SECOND roster instance runs the same runner (`run_wave5_paper_demo.py`)
against the FTMO validation account **ACCT_SLOT_B** (descriptor:
`config/engines/slot-b/account.yaml`; ctidTraderAccountId per card
1d6cd25b). This account shares the ACCT_SLOT_A cTrader app credentials on
the SAME broker connection, so its isolation rules are stricter, not
looser. **Deploy execution happens ONLY inside the Ava-approved window —
see §Approved window below. Nothing in this section authorizes an
out-of-window start.**

### Per-account lock behavior (card A1, commit cb586bdb)

One runner process PER ACCOUNT, not per host. The session lock path is
derived from the roster config's account id:

* Lock: `<root>/data/wave5_demo_paper_<account_id>.pid` (e.g.
  `wave5_demo_paper_ACCT_SLOT_B.pid`), still via pid_guard flock.
* A **same-account** duplicate start is REFUSED: exit 1,
  `Another forward test process is running (PID …)`. A **different-account**
  instance (the new ACCT_SLOT_B unit) is no longer refused at the lock level.
* Account id is validated `^[A-Za-z0-9_-]+$`; a missing/unsafe id fails
  closed (exit 2) — no path traversal into the lock filename.
* `--legacy` mode keeps the historical fixed `data/wave5_demo_paper.pid`.
* **Migration note:** the running ACCT_SLOT_A unit still holds the OLD lock
  path until its next restart. That is fine — do NOT restart it to
  "migrate" the lock (see §Approved window). After any future ACCT_SLOT_A
  restart it adopts the per-account path.

### New user unit `ayumi-demo-roster-slot-b.service`

The A2-staged unit at the canonical staged path
`config/systemd/user/ayumi-demo-roster-slot-b.service`
(merged to main as ad16c499; branch `build/c8768f31-a2-r1` @ aa93bd60,
card c8768f31, Rin APPROVE r2) differs from
`deploy/systemd/ayumi-demo-roster.service` (the ACCT_SLOT_A unit) in the
following REAL, verified ways:

1. **Identity**: `Description=... (cTrader validation account ACCT_SLOT_B)`
   and `SyslogIdentifier=ayumi-demo-roster-slot-b` (separate journald
   stream from the ACCT_SLOT_A unit).
2. **Config path**: `ExecStart` points at the A2 roster config
   `/home/<user>/projects/Ayumi/config/engines/slot-b/demo-roster.yaml`
   (verify it exists and carries `transport: broker` before enable —
   §Broker-IPC-only dial rule).
3. **Invocation**: the staged unit runs the runner as module
   `forex_bot.run_wave5_paper_demo` with an explicit `--transport auto`
   flag; the ACCT_SLOT_A unit uses the bare `run_wave5_paper_demo` module
   name and no `--transport` flag (transport comes from the config).
4. **Checkout**: WorkingDirectory/PYTHONPATH anchor the MAIN checkout
   `/home/<user>/projects/Ayumi` — NOT the shared service tree
   `/home/<user>/services/ayumi-engine` the ACCT_SLOT_A unit pins.
5. **Environment**: the staged unit carries
   `EnvironmentFile=/home/<user>/projects/Ayumi/.env` (shared) and
   deliberately NO `AYUMI_BROKER_ROOT` env — credential resolution rides
   broker IPC, not the store path (A2 unit header). The ACCT_SLOT_A unit
   exports `AYUMI_BROKER_ROOT` instead.
6. **Restart tuning**: see the exit-contract note below — the staged
   unit's restart directives NOW MATCH the ACCT_SLOT_A unit's
   (`Restart=on-failure`, `RestartPreventExitStatus="2 1"`,
   `RestartSec=10s`, `StartLimitIntervalSec=0`); the genuine remaining
   per-account differences are items 1-5.

Install (in-window only):

```bash
cp config/systemd/user/ayumi-demo-roster-slot-b.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ayumi-demo-roster-slot-b
```

### Broker-IPC-only dial rule (CB1 RULE #1, account.yaml)

The ACCT_SLOT_B roster config MUST carry:

```yaml
transport: broker
broker_socket: /home/<user>/projects/Ayumi/data/ctrader-broker.sock
```

**Never `transport: direct` for this account.** Both accounts share one
cTrader app identity; the broker daemon is the sole session owner. A
direct dial from this second runner would evict the daemon-held session
(taking down the ACCT_SLOT_A engine with it). The runner's transport seam
enforces this fail-loud: broker-before-glue and direct-after-cutover both
exit 2 — a direct-dial misconfig on ACCT_SLOT_B must fail closed at start,
never silently dial. The DEMO-host-only rule (AC5) is unchanged and still
applies to this instance.

### Never blind-start alongside a broker cutover (restated)

Unchanged from the ACCT_SLOT_A runbook (§PRE-FLIGHT item 5): the live start
is an owner-coordinated deploy step — **never blind-start alongside a
broker cutover** (see ctrader-broker-runbook §coexistence). For this
second instance this is doubly true: its start itself dials the broker
daemon via IPC.

### Approved window + staged-restart rules (Ava ruling 2026-11-29)

* **Approved window: Monday 2026-11-30 12:00Z–20:00Z** — after the
  05:17Z backup, well before the 22:00Z forex open. NOT before. If the
  window is missed, re-request; do not start late.
* Start **ONLY** the new `ayumi-demo-roster-slot-b` unit.
* **NEVER restart or stop** the running ACCT_SLOT_A roster, the broker, or
  ayumi-engine unless strictly required by the code change. If a restart
  IS required, **STOP and ask Ava first**.
* Restart-race precedent (03:15Z 2026-11-29): broker + roster restarted
  together made the roster exit fail-closed. Any restart must be
  **staged with waits**: restart one unit, verify it is fully back
  (journal heartbeats / connect line), then consider the next. Never
  batch restarts.

### Risk-budget finding (code inspection 2026-11-29)

`GATE_RISK_BUDGET` (`src/forex_bot/ame_risk.py`) is enforced **PER
ACCOUNT**: `RiskAuthority` is instantiated per engine/roster instance
with that account's `initial_balance`/equity (`risk_budget_pct`, fraction
of equity, e.g. 0.02 — constructor fail-loud validation, card 455dac59
comment block), and the gate sums at-risk `risk_fraction` values from
that instance's `open_positions_detail_provider` only
(`used + risk_fraction > self._risk_budget_pct` → reject). "Global" in
the code means all symbols/strategies **on that one account combined** —
there is no cross-account aggregation anywhere in `ame_risk.py`. This
matches Ava's ruling: 2% of THAT account's equity per instance; a
cross-account global budget is out of scope. No code change made.

### AC1–AC5 post-start checklist (ACCT_SLOT_B instance)

Run against unit `ayumi-demo-roster-slot-b` and config
`config/engines/slot-b/demo-roster.yaml`:

* **AC1 connect + roster running**: `journalctl --user -u
  ayumi-demo-roster-slot-b -n 100` shows the staged lines ×N, the
  connect, and the startup line with account ACCT_SLOT_B's symbols.
* **AC2 flat-at-start**: reconcile shows zero inherited positions on
  ACCT_SLOT_B; cross-check the broker portal for unexpected carries.
* **AC3 duplicate start REFUSED (same account)**: manual
  `--dry-run` with the ACCT_SLOT_B config while the unit runs → exit 1.
  Also confirm the ACCT_SLOT_A instance is unaffected (its unit still
  `active`, journal quiet) — the per-account locks must NOT collide.
* **AC4 kill-switch path**: startup shows `Kill switch CLEAR` (or
  documented BLOCKED state); kill/restore per the kill-switch runbook.
* **AC5 no live host**: grep the new runner/config for
  `live.ctraderapi|openapi.ctraderapi` → no hits; demo host only. For
  this instance additionally verify `transport: broker` + socket in the
  config (§Broker-IPC-only dial rule).

### Full live-service ladder (post-start, in-window)

1. `systemctl --user is-active ayumi-demo-roster-slot-b` → `active`.
2. Journal: staged lines → connect → startup line → kill-switch state
   (AC1/AC4 above).
3. Broker session: `BrokerClient(default_socket_path()).status()` via
   IPC shows the daemon session CONNECTED for BOTH accounts; the
   ACCT_SLOT_A engine/roster journals show NO eviction or reconnect.
4. Duplicate-start guard refusal demonstrated (AC3, same-account).
5. `python3 scripts/demo_roster_status.py` → exit 0; add the ACCT_SLOT_B
   roster/config slots to the census sources as applicable.
6. **Roadmap status line**: append a one-line status (unit, account,
   window, ladder verdict) to
   `docs/roadmaps/ayumi/ayumi-roadmap-v2-dec1-launch.md`
   (create the file if it does not yet exist).

### Exit contract (restart contract identical to the ACCT_SLOT_A unit)

The required unit contract for `ayumi-demo-roster-slot-b` is:

* `RestartPreventExitStatus="2 1"` — exit `0` clean stop; exit `1`
  duplicate-start refused and exit `2` human-required
  (credentials/config/transport, incl. a direct-dial misconfig on this
  account) BOTH stay DOWN, no restart loop.
* `RestartSec=10s` backoff for the auto-restart class.
* `StartLimitIntervalSec=0` — start-limit disabled (weekend-idle
  transient cycles must not trip a burst cap).
* Plus the genuine per-account differences above: its own config path
  (`config/engines/slot-b/demo-roster.yaml`), its own journald identity
  (`ayumi-demo-roster-slot-b`), and the account itself (ACCT_SLOT_B vs
  ACCT_SLOT_A).

**r1 verification note — resolved:** the r1 docs-only finding flagged
that the staged unit then carried `RestartPreventExitStatus=2`,
`RestartSec=5s`, and `StartLimitIntervalSec=600`/`StartLimitBurst=10`.
That divergence was subsequently fixed: A2 REWORK r1 (branch
`build/c8768f31-a2-r1` @ aa93bd60, Rin APPROVE r2) aligned the unit to
`RestartPreventExitStatus="2 1"`, `RestartSec=10s`, and
`StartLimitIntervalSec=0`, and was merged to main as ad16c499. The
staged unit now matches the sibling contract above; no pre-install
reconciliation action remains.

## Status surface (card efccc5b9)

One command → complete demo-roster status (markdown + JSON):

```bash
python3 scripts/demo_roster_status.py \
  --out reports/demo-roster-status.md --json reports/demo-roster-status.json
# no flags → markdown on stdout; --json writes the JSON report;
# --out additionally writes the markdown file
```

Sections (report order; broker health is the PRIMARY line):

1. **Broker health (PRIMARY)** — CB1 `BrokerClient(default_socket_path()).status()`.
   Down renders a loud `BROKER DOWN: …` line (mirrors `broker_status_or_die()`)
   and forces a failed verdict — no silent degrade. Surfaces the status
   snapshot fields: connected / session_state / account_id / token TTL /
   feed subscribers.
2. **Engine unit** — `systemctl --user is-active ayumi-demo-roster`
   (+ `show -p SubState --value`).
3. **Roster config** — `config/engines/slot-a/demo-roster.yaml` slot census
   (enabled/disabled counts + per-slot strategy/symbol/tf/enabled).
4. **AME watched manifest** — the canonical drop path
   `config/engines/slot-a/watched/manifest.yaml` (traced from
   `ame_config_watcher` consumers: `ame_engine --config`); slots rendered
   when present, honest "no AME manifest" otherwise.
5. **Per-strategy fills + win/loss** — TradeLogger CSV journal
   (`logs/wave5_demo_paper/*.csv` under the unit's WorkingDirectory); win =
   closed pnl > 0 (mirrors `TradeLogger.get_summary`). No journal → explicit
   zero-fill state. **Never fabricated.**
6. **Daily DD vs FTMO limits** — realized-PnL proxy vs the roster
   `starting_balance`; the daily window is the risk guard's 17:00
   America/Toronto trading-day rollover (`risk_guard._TRADING_TZ`). Limits
   are read from the runner's explicit `FTMOConfig(...)` override in
   `src/forex_bot/run_wave5_paper_demo.py` (documented fallback:
   `src/forex_bot/risk/ftmo_params.py` dataclass defaults — 10 trades/day,
   3 concurrent). The cited source module is carried in the JSON
   (`ftmo_limits.source`) — never silently hardcoded.
7. **Credential probe** — last exit + age from
   `data/ops/ctrader_credential_health.jsonl` (probe-log fallback).

Exit contract (cron-callable; simple and loud; checked in priority order):

| code | meaning |
|---|---|
| `0` | healthy — broker reachable AND connected AND unit active AND probe ok |
| `3` | broker down (socket error / status not connected / module unavailable) |
| `1` | credential probe failed (last exit_code ≠ 0) or no probe record |
| `2` | unit not active (inactive / failed / systemctl unavailable) |

Every nonzero path also prints a loud one-line reason to stderr. A probe
that passed but is older than 26 h reports `stale` — loud but non-fatal
(the probe itself did not fail; only a failed/missing probe gates exit 1).

Path resolution: data-side sources anchor to the canonical broker root
(`AYUMI_BROKER_ROOT`, default `/home/<user>/projects/Ayumi`). The fills
journal is searched at `$AYUMI_DEMO_TRADE_LOGS` →
`<broker_root>/services/ayumi-engine/logs/wave5_demo_paper` (the systemd
unit's WorkingDirectory) → `<repo>/logs/wave5_demo_paper`. Honesty rule:
any missing source renders an explicit not-available/zero state — the
report never invents fills, probes, or states.

