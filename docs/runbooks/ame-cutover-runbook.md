# AME Cutover Runbook (AME-17 light) — pid 34400 → `ayumi-engine@ACCT_SLOT_A`

**Card:** a4534180-207e-441f-9bca-3e54938be8da · **Sprint:** 2026-11-04-ame-rebuild
**Stage:** 2 execution document — prepared and packaged by Stage 1 (this package is what Rin approves; nothing here has been EXECUTED yet).
**Rework 1 (2026-11-04, Rin REWORK verdict):** R1 systemd-manager hard gate (§1 S1) + F-B pinned-launcher archive (§3.2/§6) + F-C wording fix (§4.2). Code/tests/staged config untouched per verdict; re-review covers this runbook delta + ledger only.
**Host:** node `ava-worker-local` (hostname MUST print `2d62682c58e2`; canary `/etc/ayumi-build-canary` present).
**Transport rule (binding, Rin F4):** every exec carries BOTH parameters — `exec(command=..., host="node", node="ava-worker-local")`. First remote command of a session asserts `hostname` + canary.
**Absolute gate:** pid 34400 is NO-TOUCH until §4 step 2 of this runbook says otherwise, and then only by this runbook's own sequence. NO live login to account ACCT_SLOT_A outside this window. Paper/demo only (AME-13).

---

## 1. Before the window (gating preconditions — every box checked or STOP)

1. **S1 — SUPERVISION-MODE GATE (Amendment 1.1.1, owner-authorized 2026-11-04 — blocking for ANY window; supersedes the R1 systemd-manager hard gate, intent preserved):** a window may open ONLY when all three parts pass. **Binding intent, preserved verbatim: never silently cut over without supervision OR a recorded owner authorization.**
   - **(a) Owner-authorization record present.** The recorded owner decision (card a4534180, ask_user 2026-11-04 ~13:30 EST) authorizes NO-SUPERVISION operation on ava-worker-local until the owner-provisioned server arrives (ETA later this month): "For now the worker node can't support systemd. I will authorize us continuing without that supervision for now but we'll revisit later this month when I get the new server for you setup." — Owner, ask_user 2026-11-04 ~13:30 EST. If the record is absent or revoked ⇒ **FAIL FAST**: supervision is required; exit NONZERO.
   - **(b) NO-SUPERVISION MODE marker logged.** Before ANY §4.4/§4.5 step (or any §6 systemd step), the window log must record the literal marker `NO-SUPERVISION MODE (owner-authorized 2026-11-04)`. A §4.4/§4.5 step attempted without that marker in the log is a STOP condition.
   - **(c) Supervisor absence journaled as a deviation.** The window record notes: no systemd manager on this host — recorded node state 2026-11-04: PID 1 = `/bin/bash /usr/local/bin/start-worker.sh`, `/run/systemd/system` ABSENT — so process-lifetime monitoring and crash-restart revert to operator observation until the new server lands. Do NOT install, enable, or improvise a systemd manager (owner decision, not a builder action). The systemd template requirement (REQ AME-9 / ADR-5) stays IN FORCE for the future owner-provisioned server — deferred here, NOT deleted.
   (All §4/§6 annotations marked manager-gated are gated on THIS three-part acknowledgment — §1 S1 as amended — not on a functioning systemd manager.)
2. **Owner notified BEFORE the window** — Owner has acknowledged the scheduled window time and the rollback posture. No window without this.
3. Rin has APPROVED the Stage-1 cutover package (diff + runbook + unit + config + dry-run evidence), and the **owner readiness notice** is posted.
4. Orchestrator (not the builder) owns: window scheduling, queue writes, card-status moves, merges.
5. Token pre-flight (§3.1) passed within the hour.
6. Rollback viability pre-flight (§3.2) passed.

## 2. Timing rationale — why the window sits at the FTMO day boundary

- FTMO's documented trading-day boundary is **00:00 CE(S)T**. AME's internal day key rolls at **America/Toronto midnight** (Owner ruling 2026-07-17, mirrored in `src/forex_bot/ame_risk.py`); the dollar math is identical and only the reset hour differs — the CE(S)T boundary is pinned here as the window anchor (A6 record, Rin F2 "boundary cleanliness variant").
- **Window = shortly AFTER 00:00 CE(S)T**, so the fresh FTMO trading day has just opened: day-cap seeding at AME boot reads a clean, just-rolled deal history, and a mid-window rollback cannot strand a half-consumed daily budget in either direction.
- **Day-caps seed from broker deal history at AME boot** (Slice C machinery, `RiskAuthority.seed_from_deals`): a restart or cutover never resets the daily budget — today's realized deals re-seed the counters (AME-5 continuity).
- **4 trades/day is a CAP, not a constant** (Rin F3): `MAX_TRADES_PER_DAY = 4` (all slots combined) is the currently accepted cap (owner-accepted 2026-11-04, revisit-for-HFT noted). It may be adjusted by owner decision; the runbook never treats the number as fixed.

## 3. Pre-flight (T-minus, read-only)

### 3.1 Token live-fetch pre-flight (expiry → exit-2 human path)
```bash
exec(host="node", node="ava-worker-local", command='''
hostname; cat /etc/ayumi-build-canary
cd /home/<user>/projects/Ayumi && PYTHONPATH=src/forex_bot:src \
  .venv/bin/python -c "
from adapters.ctrader.credential_store import CredentialStore
from adapters.ctrader.token_lifecycle import TokenLifecycle
tok = TokenLifecycle(CredentialStore('.env')).ensure_valid()
print('TOKEN-OK', bool(tok))"
''')
```
- `TOKEN-OK True` → proceed.
- Failure routing is the engine's own exit contract: retryable refresh fault → `TransientSessionError` → **exit 3** (systemd restarts with backoff); non-retryable expiry → `CredentialError` → **exit 2 = HUMAN PATH**: stop, a human re-issues the token, restart §3. DO NOT loop retries at the window.

### 3.2 Rollback viability pre-flight (one of these failing = STOP before window)
```bash
test -f /home/<user>/projects/Ayumi/src/forex_bot/run_paper_engine.py && echo LAUNCHER-PRESENT
test -x /home/<user>/projects/Ayumi/.venv/bin/python && echo VENV-PRESENT
ps -p 34400 -o pid,cmd --no-headers   # legacy engine alive and untouched
systemctl list-unit-files 'ayumi-engine@*'   # manager-gated (§1 S1 as amended — acknowledgment-gated per Amendment 1.1.1); Stage-1 expectation: not installed
# F-B pinned launcher (Stage-2 entry precondition) — verify before any window:
cd /home/<user>/projects/Ayumi/rollbacks/a4534180 && sha256sum -c SHA256SUMS && echo PINNED-LAUNCHER-OK
sha256sum /home/<user>/projects/Ayumi/src/forex_bot/run_paper_engine.py   # must equal the pinned hash 2e481d26f44a…11f51
```
**Named risk + F-B disposition (Rin 2026-11-04; resolved by card 1ab53324):** the launcher was historically `src/forex_bot/run_wave5_paper_demo.py`, **UNTRACKED** in the main checkout (not in `git ls-files`). Mitigation is now prevention, not detection only: a **pinned archive** exists at `/home/<user>/projects/Ayumi/rollbacks/a4534180/` — historical pre-rename pin `run_wave5_paper_demo.py` (+ `SHA256SUMS` sidecar), byte-identical to the then-live untracked file, sha256 `2e481d26f44a6ec84f5382429e952014aa9573fcb841fce76124c885c4111f51` (= Rin's recorded pin); the post-rename pin `run_paper_engine.py` (same hash) joins it in the archive + `SHA256SUMS`; a mirror copy of both pins lives in the gateway ledger at `data/bqes2/a4534180-207e-441f-9bca-3e54938be8da/pinned-launcher/`. If the live copy is missing or hash-divergent at pre-flight, restore it from the pinned archive (`cp rollbacks/a4534180/run_paper_engine.py src/forex_bot/`) and re-verify before the window. RESOLUTION (card 1ab53324): the launcher is now TRACKED on main as `src/forex_bot/run_paper_engine.py`, committed byte-identical to the pin; the pre-rename untracked copy `run_wave5_paper_demo.py` may linger in the main checkout until orchestrator post-merge cleanup.

### 3.3 Config pins (Rin F2)
- Mode `demo`, host `demo.ctraderapi.com` (AME-13 endpoint pin verified in scoped suite: demo+live-host → `EndpointViolationError` → exit 2, before any network).
- `--initial-balance 10000` = the account's **real Initial Simulated Capital** (wave5 `starting_balance: 10000` == `FTMO_REFERENCE_ACCOUNT_SIZE`). At the window, verify against the broker-reported balance from Phase A artifacts; unexplained drift = ABORT A4 posture, exit-2 human path.

## 4. Cutover sequence (window execution — orchestrator-authorized only)

1. Re-confirm §1 boxes. Assert transport (`hostname` = `2d62682c58e2`, canary present).
2. **Retire the legacy engine** (the ONLY touch of pid 34400, by this runbook):
   ```bash
   kill -TERM 34400; sleep 5; ps -p 34400 --no-headers || echo LEGACY-STOPPED
   tail -5 /tmp/paper_demo_kztrend6.log   # capture final legacy state
   ```
   If it is still alive after the 5s sleep (TERM ignored/ineffective): send `kill -TERM` once more, wait another 5s, then escalate — do NOT `kill -9` without owner sign-off.
3. **Verify the session is released** — no cTrader connection for ACCT_SLOT_A remains (legacy log shows shutdown; no other holder).
4. **Install the staged unit** (**manager-gated — §1 S1 as amended: gated on the §1 S1 three-part acknowledgment — NO-SUPERVISION MODE marker logged — not on a functioning manager**; byte-identical copies of the staged files; record SHA256s in the card ledger):
   **SKIP ON AVA-WORKER-LOCAL (Amendment 1.1.1, owner decision 2026-11-04 — Rin rework H1):** this host has no systemd manager (verified live: PID 1 = `/bin/bash /usr/local/bin/start-worker.sh`, `/run/systemd/system` ABSENT, `systemctl is-system-running` → offline, exit 1). The install block below is preserved VERBATIM for the future owner-provisioned server (REQ AME-9/ADR-5 era) — do NOT attempt it here; on this node the unit stays STAGED in-repo and execution proceeds via the §4.5 bare-process path.
   ```bash
   cd /home/<user>/projects/Ayumi
   cp config/engines/slot-a/cutover/ayumi-engine@.service /etc/systemd/system/ayumi-engine@.service
   mkdir -p /etc/systemd/system/ayumi-engine@ACCT_SLOT_A.service.d
   cp config/engines/slot-a/cutover/ayumi-engine@ACCT_SLOT_A.service.d/override.conf \
      /etc/systemd/system/ayumi-engine@ACCT_SLOT_A.service.d/override.conf
   cp config/engines/slot-a/cutover/logrotate-ame.conf /etc/logrotate.d/ayumi-ame
   systemctl daemon-reload
   ```
5. **Start AME** (**manager-gated — §1 S1 as amended: gated on the §1 S1 three-part acknowledgment, Amendment 1.1.1**). The NO-SUPERVISION MODE marker (§1 S1(b)) gates whichever path executes:
   - **THIS NODE (ava-worker-local) — bare-process start (Rin rework H1; systemd start impossible here, §4.4 SKIP).** ONE paste, derived EXACTLY from the staged unit's effective ExecStart (`override.conf` wins over the template per systemd override rules) + `WorkingDirectory` + `Environment`; daemonized `setsid nohup` like the §6 legacy relaunch (systemd's Type=simple supervision is absent — restart-on-death reverts to operator observation per §1 S1(c); the AME-10 transient class, exit 3, is journaled as an operator-observed deviation, not auto-restarted); stdout/stderr ride the persistent per-account file log (no journal on this host; REQ AME-9: never /tmp):
   ```bash
   cd /home/<user>/projects/Ayumi && PYTHONPATH=/home/<user>/projects/Ayumi/src/forex_bot:/home/<user>/projects/Ayumi/src setsid nohup .venv/bin/python -m ame_engine --account ACCT_SLOT_A --mode demo --host demo.ctraderapi.com --port 5035 --symbol EURUSD --timeframe 5 --config /home/<user>/projects/Ayumi/config/engines/slot-a/watched/manifest.yaml --initial-balance 10000 >> logs/ame/ACCT_SLOT_A/ame.log 2>&1 < /dev/null & sleep 3; pgrep -af "ame_engine --account" && echo AME-STARTED
   ```
   (Args after `--mode demo` are the override.conf additions — host/port/symbol/timeframe/config/initial-balance; PYTHONPATH is the unit's absolute Environment value, equivalent to the `src/forex_bot:src` relative form of the §6 legacy relaunch given the same cwd.)
   - **NEW-SERVER ERA — systemd path (preserved verbatim, REQ AME-9/ADR-5):** `systemctl start ayumi-engine@ACCT_SLOT_A.service`; verify `unit active`; `journalctl -u ayumi-engine@ACCT_SLOT_A -n 50`.
   Then verify boot — this node: MINUS the unit-active/journalctl checks:
   - exit code 0 so far (bare process); `pgrep -af "ame_engine --account"` alive; `tail -50 logs/ame/ACCT_SLOT_A/ame.log` in place of journalctl
   - `logs/ame/ACCT_SLOT_A/ame.log`: `[AME Engine] booted account=ACCT_SLOT_A mode=demo ... already_logged_in=0` — **ALREADY_LOGGED_IN count MUST be 0**
   - `logs/ame/ACCT_SLOT_A/status.json` fresh (`watcher.last_poll_timestamp` < 30s old, NFR-3)
   - `[AME Watchdog] started` line present; **one expected P1 `liveness_alarm`**: the legacy heartbeat file `data/heartbeat_trading.json` goes stale when pid 34400 dies — that alarm is CORRECT behavior (a real surface went stale), episode-latched, and re-arms on recovery. Do not "fix" it.
6. **kzb-100 admission via hot-toggle (S6)** — the watched-dir drop happens NOW, not before:
   ```bash
   cd /home/<user>/projects/Ayumi
   cp config/engines/slot-a/watched/manifest.yaml config/engines/slot-a/watched/manifest.yaml.pre-ame.bak
   cp config/engines/slot-a/cutover/staged-slot-manifest.yaml config/engines/slot-a/watched/manifest.yaml.new
   mv -f config/engines/slot-a/watched/manifest.yaml.new config/engines/slot-a/watched/manifest.yaml
   sleep 6; grep -A8 "slots:" config/engines/slot-a/watched/manifest.yaml
   journalctl -u ayumi-engine@ACCT_SLOT_A --since "-1 min" | grep -i "slot\|config"
   ```
   Verify: slot `eurusd-m5-kzb100-demo` admitted (`enabled: false`), status.json `watcher.config_changes_seen` incremented, **session id unchanged**.
7. **Enable flip (S2 hot-toggle):** second atomic drop of the same manifest with `enabled: true` on the kzb-100 slot. Verify apply < 5s, session id unchanged, `status.json` slots section shows the slot enabled.
8. **Callback-routing invariant (a23dd0dd §8.1)** before trusting any confirmation telemetry: after app-auth/account-auth and any reconnect, the registered message callback must be the FULL dispatcher, never a wait-only handler. Log the payloadType counter at startup and after every send-and-wait.

## 5. Reconcile + first fill (a23dd0dd Part-2, folded — Rin F1)

Artifacts under `data/bqes2/a4534180-207e-441f-9bca-3e54938be8da/recon/` (one JSON per request; each carries session id, timestamp, request/response payloadType, callback-routing assertion result). Timing budgets: **30s** deferred timeout / **35s** local wait / **120s** late-fill grace; a deferred firing later than send+35s is a ROUTING FAILURE signal (H1 signature), not a slow broker.

**Phase A — baseline census (between AME auth and first order):**
- `ProtoOAReconcileReq` → `recon/A-baseline.json` (every open order/position) + deals/history query → `recon/A-history.json` (window 2026-11-02 19:30Z → now).
- Enumerate the **38 legacy clientOrderIds** (ghost lookup key, a23dd0dd §Appendix `ac9c970e…` → `255d7fb7…`) against the census. Legacy-attributed rows: record, never mutate — H3 evidence for the orchestrator.

**Phase B — first-order attribution (hard abort):**
- First AME order(s) through the normal gateway path; within ≤35s of each send ALL of: (a) execution event on the live callback (2126/2151); (b) follow-up `ProtoOAReconcileReq` shows the order with matching clientOrderId/symbol/volume; (c) position delta matches sent volume. → `recon/B-attribution-<n>.json`.

**Phase C — steady reconciliation (every ≤10 orders and before ANY success declaration):**
- Every AME order in exactly one of confirmed-terminal / pending-live / errored. → `recon/C-recon-*.json`, terminal `verdict.json`.

### ENUMERATED ABORT CRITERIA (any one ⇒ halt cutover, hold flat, rollback per §6, artifacts to orchestrator)
- **A1 — first-order attribution mismatch** (Rin F1, hard): any of B(a)/(b)/(c) fails.
- **A2 — reconciliation mismatch (hard abort):** any indeterminate-ghost order, or confirmed+errored+pending-live ≠ submitted.
- **A3 — session violation:** any `ALREADY_LOGGED_IN` / session-conflict error or unexpected disconnect in any phase. Never retry from a second connection.
- **A4 — unexplained account delta:** balance/equity move not explained by confirmed deals.

## 6. ONE-COMMAND ROLLBACK

**Manager gate (§1 S1 as amended, Amendment 1.1.1):** the stop/disable half below is gated on the §1 S1 three-part acknowledgment (NO-SUPERVISION MODE marker logged), not on a functioning manager — on a manager-less host the two `systemctl` calls fail and the `;` chaining carries the rollback into the systemd-independent legacy relaunch (resilience property verified by Rin, F-A). **NO-SUPERVISION MODE stop path (Amendment 1.1.1):** when AME runs without a systemd unit (no manager on this host), stop it by killing the AME process directly: `pgrep -af "ame_engine --account"` (real argv: `.venv/bin/python -m ame_engine --account ACCT_SLOT_A`; module `src/forex_bot/ame_engine.py`, §8) to get the pid, then `kill -TERM <pid>`, wait, re-TERM if needed — no `kill -9` without owner sign-off — and confirm session release per §4 step 3. The `systemctl stop`/`disable` half is deferred to the new-server era (REQ AME-9/ADR-5 stay in force there). **Launcher precondition (F-B):** verify the pinned archive before any relaunch — `cd /home/<user>/projects/Ayumi/rollbacks/a4534180 && sha256sum -c SHA256SUMS` must pass, and the live `src/forex_bot/run_paper_engine.py` hash must equal the pin (`2e481d26f44a…11f51`); if the live copy is missing or hash-divergent, restore it from the pinned archive first (`cp rollbacks/a4534180/run_paper_engine.py src/forex_bot/`) so the relaunch stays byte-identical to the pinned launcher content. Run as root on the node, ONE paste:
```bash
bash -c 'systemctl stop ayumi-engine@ACCT_SLOT_A.service; systemctl disable ayumi-engine@ACCT_SLOT_A.service; cd /home/<user>/projects/Ayumi && PYTHONPATH=src/forex_bot:src setsid nohup .venv/bin/python -m run_paper_engine >> /tmp/paper_demo_kztrend6.log 2>&1 < /dev/null & sleep 3; pgrep -af run_paper_engine && echo LEGACY-RESTORED'
```
- Disables the AME unit (stop + disable; no restart; **manager-gated — §1 S1 as amended: acknowledgment-gated per Amendment 1.1.1; systemd stop/disable deferred to the new server**) and restores the **canonical launcher invocation** (cwd `/home/<user>/projects/Ayumi`, `PYTHONPATH=src/forex_bot:src`, `.venv/bin/python -m run_paper_engine`, output → `/tmp/paper_demo_kztrend6.log`, daemonized via setsid, ppid → 1). Pre-rename this invocation ran `-m run_wave5_paper_demo` (pid 34400's /proc cmdline); card 1ab53324 renamed the module byte-identically.
- Post-rollback verify: `pgrep -af run_paper_engine` (new pid, alive), log tail shows startup, `systemctl list-unit-files ayumi-engine@ACCT_SLOT_A.service` → disabled, engine log dir shows AME shutdown rows.
- Restore the watched manifest if the drop already happened: `cp config/engines/slot-a/watched/manifest.yaml.pre-ame.bak` back over the watched file (atomic mv), or leave it — the disabled unit cannot consume it.
- Report the rollback + reason to the owner and the orchestrator the same session.

## 7. Post-cutover verification (S3 evidence)

- Journal audit: `.venv/bin/python scripts/ame_journal_audit.py --account ACCT_SLOT_A` (100% of rows carry strategy id).
- ONE confirmed demo fill: journaled with strategy id + broker label `ame:<strategy_id>`; cross-check against broker deal history and Phase C `verdict.json`.
- Promo-gate telemetry counters live in `status.json` (`caps_usage`), day-cap seed continuity visible after any restart.
- `data/heartbeat_trading.json` staleness alarm noted once at cutover (expected), watchdog recovery line after AME's own surfaces take over.

## 8. Stage-1 package inventory (what Rin reviews)

| Artifact | Path |
|---|---|
| Watchdog wiring diff | `src/forex_bot/ame_engine.py` (+24 lines, 5 hunks) |
| Wiring tests | `tests/test_ame_boot.py` (3 new tests, TRUE-defaults deadline proof) |
| This runbook | `docs/runbooks/ame-cutover-runbook.md` |
| Systemd template unit | `config/engines/slot-a/cutover/ayumi-engine@.service` |
| Instance override (F2 pins) | `config/engines/slot-a/cutover/ayumi-engine@ACCT_SLOT_A.service.d/override.conf` |
| Staged slot manifest (S6 drop) | `config/engines/slot-a/cutover/staged-slot-manifest.yaml` |
| Logrotate (REQ AME-9) | `config/engines/slot-a/cutover/logrotate-ame.conf` |
| Rollback dry-run evidence | `data/bqes2/a4534180-207e-441f-9bca-3e54938be8da/` (ledger) |
| Pinned launcher archive (F-B) | node `/home/<user>/projects/Ayumi/rollbacks/a4534180/` — historical pre-rename pin `run_wave5_paper_demo.py` + post-rename pin `run_paper_engine.py` (same sha256 `2e481d26f44a…11f51`), one `SHA256SUMS`; gateway mirror `data/bqes2/a4534180-207e-441f-9bca-3e54938be8da/pinned-launcher/` |
| Renamed launcher (F-B resolution, card 1ab53324) | `src/forex_bot/run_paper_engine.py` — byte-identical rename of `run_wave5_paper_demo.py` |
| Active-reference sweep (card 1ab53324) | `docs/runbooks/ame-cutover-runbook.md` §3.2/§6/§8 · `src/forex_bot/hopper/runner.py` demo_wiring probe · `tests/conftest.py` engine-detection signatures |

**C1 anchor analysis (wiring diff):** F1 (`_setup_logging` def above `__main__` guard) — untouched, insertions above it shift line numbers only; F4 (`_REPO_ROOT = parents[2]`, engine :56) — untouched; F5 (`_wire_feed_to_hub` typed tick routing :74-93) — untouched; `ame_session_layer.py` :35/:54-77 — file untouched. Freeze sets (connection_manager / token_manager / open_api_spot_feed / risk_guard / kill_switch) — zero diff. `ame_control_plane.py` — untouched by this wiring (watchdog composed from it, no edits needed).

---

## 9. Watched-manifest producer — `scripts/factory/deploy_roster.py` (card 38eed310)

**Purpose:** convert an FTMO paper-staging report (`ftmo_staging.json`, schema
`ftmo_paper_staging_v1`) joined against the paper roster artifact
(`config/engines/slot-a/demo-roster.yaml`, schema `demo_roster_v1`) into an
`ame.slots/1` watched-manifest and drop it onto the engine's watched path
(`config/engines/slot-a/watched/manifest.yaml`) — zero-code-change qualifier
admission (S6), the producer half of the §8 staged-slot-manifest flow.

**Frozen shapes + semantics:** `docs/runbooks/deploy-roster-stub-contract.md`
(card 38eed310) — pinned against the merged C4 receipt
(`hopper_wave_receipt_v1`, `src/forex_bot/hopper/runner.py:503-518`) and the
real staging/roster writers. Rin review gate: contract-vs-real conformance.

### 9.1 Operator flow

```bash
# 1. ALWAYS dry-run first — prints the manifest to stdout, writes NOTHING,
#    and skips the broker gate (nothing is enqueued):
python3 scripts/factory/deploy_roster.py \
  --staging <wave_dir>/ftmo_staging.json --wave-id <wave_slug> --dry-run

# 2. REAL drop — broker-health gate (CB1) runs first: broker must be
#    reachable AND connected over the IPC socket, or the producer refuses
#    LOUD (named stderr line, exit 3, NOTHING written — no fallback):
python3 scripts/factory/deploy_roster.py \
  --staging <wave_dir>/ftmo_staging.json --wave-id <wave_slug>

# 3. ENABLED slots (exception path): explicit flag AND named authorizer,
#    recorded in the emitted log line. DEFAULT is enabled:false for every
#    slot (manual approve). AUTO-ENABLE ON HOLD — no other enable path:
python3 scripts/factory/deploy_roster.py \
  --staging <wave_dir>/ftmo_staging.json --wave-id <wave_slug> \
  --enable --authorizer <who>
```

### 9.2 Mechanics the operator must know

- **Atomic drop (HARD requirement):** the producer writes
  `manifest.yaml.new` (fsync) then `os.replace`s it over the watched path —
  the `ConfigWatcher` full-reads per poll and can never parse a partial
  drop. Applied drops are journaled by the watcher within its poll budget
  (<5 s p95, REQ AME-3).
- **The drop REPLACES the manifest wholesale.** Slots absent from the new
  doc are REMOVED by the watcher (e.g. the seeded `eurusd-m5-demo` does not
  survive a drop unless the operator includes it). Check the dry-run output
  before dropping.
- **Validation is reused, never duplicated:** the produced manifest must
  pass the real `src/forex_bot/ame_slots.py parse_slots_config` — schema,
  unknown keys, and NEVER-APPLY (`mode`/`account`/`account_id`/`kill_state`/
  `kill_switch`) rejections are loud at the manifest boundary and name the
  field (exit 2, nothing written). Input reports legitimately carry
  same-named fields (`mode: paper_only` in staging, `account:` in the
  roster) — those are schema fields, not hot-drop keys, and never a
  rejection.
- **slot_id convention** (deterministic, byte-stable re-runs):
  `f"{symbol.lower()}-{tf}-{wave_id}"` — tf is int minutes
  (`eurusd-5-<wave>`, `xauusd-15-<wave>`), per
  `src/forex_bot/ame_contract_fixture.py:106`.
- **Join rule (fail closed):** every `qualified` candidate_id must resolve
  to exactly one roster strategy row (family → slot `strategy`, `tf` M<int>
  → minutes, `params` carried). Qualified-but-unrostered ids are a loud
  exit 2 naming the id — regenerate/extend the paper roster first; the
  producer never fabricates a slot.
- **Exit codes:** 0 ok · 2 usage/malformed/NEVER-APPLY (field named) ·
  3 broker gate refused (reachable-or-connected failure).

### 9.3 Verification battery (targeted, HR5 — full suite stays Owner-gated)

```bash
TEST_SCOPE_PY_PYTEST="/home/<user>/projects/Ayumi/.venv/bin/python -m pytest" \
  bash scripts/run_test_scope.sh tests/factory/test_deploy_roster.py
```

22 tests: happy stub → disabled manifest (byte-stable re-runs), enable+
authorizer log line, dry-run no-write, NEVER-APPLY manifest-boundary
rejection, malformed staging/roster rejections, broker down/not-connected/
protocol refusal (exit 3, nothing written), atomic-rename no-partial-reads
(concurrent reader proof), and the REAL `ConfigWatcher` poll loop applying
produced drops journaled <5 s. Mock broker/engine only — never a live
session.
