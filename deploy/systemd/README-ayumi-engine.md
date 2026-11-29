# ayumi-engine.service — always-on engine live bar writer (card 36b7e91f)

User-scope systemd service (`systemctl --user`) for `<user>` on
primary-host, wrapping the card 8254eefb run-mode from merged main
`97bf43fb`. NOT via cpu_guard.

## What runs

| | |
|---|---|
| Checkout | worktree `wt/36b7e91f-service` (branch `deploy/36b7e91f-engine-service`, exactly main `97bf43fb` + this unit) |
| Entry | `storage.market_duckdb_writer` (EURUSD,GBPUSD,USDJPY,XAUUSD @ M15/M30/H1) |
| Database | `/home/<user>/projects/Ayumi/data/ayumi_market.duckdb` (canonical; single-writer via fcntl `<db>.lock`) |
| Credentials | canonical `.env` in the main checkout via `AME_TEST_CREDENTIAL_ROOT`; no secret values in the unit, never logged |
| Ports | none bound — outbound `demo.ctraderapi.com:5035` only |

## Install

```bash
cp deploy/systemd/ayumi-engine.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ayumi-engine
```

## Exit contract

* `0` clean stop (SIGTERM → writer `close()`; no half-written bars)
* `2` human-required (credentials/config) → `RestartPreventExitStatus=2`:
  unit stays DOWN, page a human
* `3` transient feed failure → auto-restart (`RestartSec=10s`). The
  weekend-idle feed escalates `heartbeat_silence_30s → degraded → failed`,
  so expect an exit-3 cycle roughly every ~2min until Sunday 22:00Z open
  (journal signature: `market_data FAILED — exiting transient (3)`).
  `StartLimitIntervalSec=0` keeps the supervisor restarting through the
  closed market instead of tripping a burst cap; at open, the first cycle
  connects and bars flow. Each cycle closes the DB cleanly.
* `1` unexpected → auto-restart

## Verify

```bash
systemctl --user status ayumi-engine
journalctl --user -u ayumi-engine -f          # [LiveWriter] heartbeats /30s
systemctl --user show -p MainPID,Result,NRestarts ayumi-engine
python3 scripts/check_bar_freshness.py        # after market open
```

## Reboot survival

`WantedBy=default.target` + `loginctl show-user <user> -p Linger` must
be `Linger=yes` (already set on this host). `systemctl --user is-enabled
ayumi-engine` → `enabled`. Persistent journal is on (`/var/log/journal`).

## Coexistence

`ayumi-credential-probe.timer` (daily 06:00 UTC) and the writer share the
same `CredentialStore` + `TokenLifecycle` machinery; token refreshes
serialize on a cross-process `fcntl.flock` (stale-lock steal, kernel
releases on process death) and `.env` updates are atomic `os.replace` —
no credential-file lock contention.

## Rollback

```bash
systemctl --user disable --now ayumi-engine
rm ~/.config/systemd/user/ayumi-engine.service
systemctl --user daemon-reload
```
