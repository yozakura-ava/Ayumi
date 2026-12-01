# ayumi-engine service runbook (production checkout: /home/<user>/services/ayumi-engine)

> LIVE — clone-swap flip completed 2026-12-01 (card 86a4184e; PRs #30/#32).
> Supersedes the 2026-11-20 relocation draft below where they differ.

## Production layout (current, 2026-12-01)

- **Checkout:** `/home/ava-agent/services/ayumi-engine` is a **direct clone of
  `origin/main`** (flip completed 2026-12-01). Deploy = `git fetch` +
  `git merge --ff-only` + roster restart. Rollback tree:
  `ayumi-engine.bak-20261201`. NEVER deploy individual cards outside the
  weekly Wednesday dist-release windows (Tomoe-only, Craig present).
- Residue from the flip (dev-checkout alignment D3, watchdog re-point,
  placeholder copies): card `2b99e705-ed1a-41ba-9697-345b678acf30`.

## Production layout (2026-11-20 relocation, historical)

- **Unit:** user unit `~/.config/systemd/user/ayumi-engine.service` (always `systemctl --user`, never bare `systemctl`).
- **Checkout:** `/home/<user>/services/ayumi-engine` @ `761445b5` (relocated 2026-11-20 00:00:58Z from `projects/Ayumi/wt/36b7e91f-service`).
- **Runtime data carried with the checkout:** `data/bqes2/*` (copied via `cp -a`).
- **Unchanged:** venv `/home/<user>/projects/Ayumi/.venv`, `AME_TEST_CREDENTIAL_ROOT=/home/<user>/projects/Ayumi`, `EnvironmentFile=/home/<user>/projects/Ayumi/.env`, DB `/home/<user>/projects/Ayumi/data/ayumi_market.duckdb`, broker ordering (`Wants/After=ayumi-ctrader-broker.service`), `StartLimitIntervalSec=0`.

## Common operations

```bash
systemctl --user status ayumi-engine
systemctl --user restart ayumi-engine          # ONE restart; verify before any retry
systemctl --user is-active ayumi-engine
journalctl --user -u ayumi-engine -f
journalctl --user -u ayumi-engine --since 'YYYY-MM-DD HH:MM:SS'
```

After any unit-file edit: `systemctl --user daemon-reload` **before** restart.

## Post-restart verification (within 120s)

1. `systemctl --user is-active` → `active`.
2. Journal shows `[LiveWriter]` heartbeats every 30s (`bars=`, `gaps=`, `write_errors=`, `feed_ok=`).
3. **Error signatures to retire/watch:** any `CHDIR` failure, traceback, restart-loop burst.
4. Distinguish designed vs faulty: clean `stopped exit=0` + clean DB close + restart is the documented transient path; a `CHDIR` failure means the checkout path is wrong — revert unit paths, daemon-reload, restart once, verify.

## Risk budget scope (card 69019cc2, code inspection 2026-11-29)

`GATE_RISK_BUDGET` in `src/forex_bot/ame_risk.py` is enforced **PER
ACCOUNT**: one `RiskAuthority` per engine instance, budget = 2% of THAT
account's equity (`risk_budget_pct`, card 455dac59), at-risk positions
summed from that instance's provider only. "Global" in the code means
all symbols on the one account combined — no cross-account aggregation
exists. Per Ava ruling 2026-11-29, the cross-account global budget is
out of scope; per-account is the verified, unchanged behavior. Details:
docs/runbooks/demo-roster-deploy.md §Risk-budget finding (second
instance).

## Rollback

Point `WorkingDirectory` and `PYTHONPATH` back to the previous checkout, then `daemon-reload` + one restart, and verify per the checklist above.

## Broker-IPC-only credential resolution (card c8768f31, 2026-11-29)

Validation account ACCT_SLOT_B shares the ACCT_SLOT_A cTrader connection app
credentials (card 1d6cd25b) and its demo roster
(`config/engines/slot-b/demo-roster.yaml`) pins `transport: broker`.

**All credential resolution for the ACCT_SLOT_B roster MUST ride broker IPC**
over `data/ctrader-broker.sock`: the broker daemon is the sole owner of the
session and holds the credentials; the engine process only passes the
account id over the socket. The engine never reads account credentials and
no credential material appears in the roster config, the user unit
(`config/systemd/user/ayumi-demo-roster-slot-b.service`), or any log.

**Why a direct side-process dial is forbidden:** cTrader allows one active
session per connection/app-credential set. A direct dial from any process
other than the broker daemon authenticates with the same app credentials
and **evicts the daemon-held session**, killing the ACCT_SLOT_A feed and the
shared connection with it. This is why the runner's post-cutover seam fails
loud (exit 2) on any direct-connect path while a broker session exists —
there is no silent fallback, by design.

Operational rule: if the ACCT_SLOT_B roster loses its feed, check the broker
daemon first (`journalctl --user -u ayumi-ctrader-broker`); never "fix" it
by starting a direct session.

## Update procedure (deploy-from-main clone swap, card 86a4184e)

Deploy = fetch + clone-swap + positions-gated roster restart (2026-12-01, T0-verified):

1. Fresh clone: `git clone git@github-yozakura:yozakura-ava/Ayumi.git ayumi-engine-next` (same filesystem as `services/ayumi-engine`, ext4 — the `mv` rollback stays instant and open fds stay valid).
2. Carry over runtime-local state: `data/`, `logs/`, numeric config dirs, `chmod 600` all `account*.yaml`/`account.local.yaml` (0600).
3. Gates: `py_compile` all `src/**/*.py` + smoke import under the unit PYTHONPATH (`AYUMI_BROKER_ROOT=… .venv python -c "import ctrader_broker, run_wave5_paper_demo, storage.market_duckdb_writer"`); slot↔account mapping vs broker `accounts_held` (broker IPC only).
4. **Sanitizer sweep (mandatory): `grep -rn '/home/<user>' src config` must return ZERO live-path hits.** The fresh-history import (id recorded in card 86a4184e's T0 verify record) baked `/home/<user>/` placeholders into runtime defaults and slot YAMLs; missing this gate fail-closes both rosters at restart (2026-12-01 incident: `broker_socket:` placeholder in `slot-{a,b}/demo-roster.yaml` + `DEFAULT_BROKER_ROOT`/`DEFAULT_SNAPSHOT_PATH` placeholders → binding guard refused to trade). Env overrides do NOT save you: config YAML `broker_socket:` takes priority over `AYUMI_CTRADER_BROKER_SOCKET`.
5. Stop both roster units; `mv ayumi-engine ayumi-engine.bak-<date> && mv ayumi-engine-next ayumi-engine`; start both rosters. Broker daemon is NEVER restarted (holds the single cTrader connection).
6. Verify: both units active; journal shows `roster account binding active … verified against accounts_held` per roster; positions before/after via broker IPC (no lost positions).
7. Rollback at any anomaly: `mv` back + restart rosters; never debug live.

## Update procedure (legacy checkout relocation — superseded)

```bash
git clone <source> /home/<user>/services/ayumi-engine
git -C /home/<user>/services/ayumi-engine rev-parse HEAD   # must match expected
cp -a <source>/data/bqes2 /home/<user>/services/ayumi-engine/data/
# edit ONLY WorkingDirectory + PYTHONPATH in the user unit; daemon-reload; restart once
```
