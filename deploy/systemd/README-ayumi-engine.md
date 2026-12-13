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

## Restart / feed-loss truth table (card c321d014)

What the engine does with each observed restart / feed-loss condition,
post-sprint. Every row cites the pinning card and the test that proves
it (verified 2026-12-13 at main `c61fd7cd`).

| # | Condition | Behavior | Card | Proof |
|---|---|---|---|---|
| 1 | Positions IPC client is `None` (feed loss / disconnect) and `reconcile_positions` replies `[]` | Empty reply classified `None` — UNKNOWN, fail-closed; every tracked ladder entry is kept | 882bb953 | `forward_test_engine.py:1063-1064` (`_classify_positions_read`); test `tests/test_per_tick_position_read_unknown.py:72` `test_feed_loss_keeps_exit_management_and_recovery_confirms` |
| 2 | Feed not yet connected (pre-connect read) | Same UNKNOWN path: `client is None` ⇒ disconnect reply, never broker-truth 0.0; ladder volume truth read returns `None` ⇒ stay pending, no re-send | 882bb953 | `tests/test_per_tick_position_read_unknown.py:11` (contract docstring line); `ladder.py:1076-1077` accessor-absent ⇒ `None` |
| 3 | Connected read, position pid missing from rows | 0.0 = genuine external close; ladder state drops (exit management handed to recovery/readopt) | 882bb953 | `tests/test_per_tick_position_read_unknown.py:183` ("connected missing-pid read is broker truth — state must drop") |
| 4 | Connected read, zero-volume row / genuinely empty book | 0.0 broker truth, unchanged; zero-volume row still drops ladder state externally | 882bb953 | `tests/test_per_tick_position_read_unknown.py:162` `test_connected_zero_volume_row_still_drops_externally`; accessor pins `:208-210` |
| 5 | Tracked state absent from a successful reconcile read (dropped legacy state) | Startup + periodic readopt sweep re-adopts the open position; transient registration failures are retryable, not unmanaged | 42efeb37 | `tests/unit/adapters/ctrader/test_ladder_readopt_untracked.py:55` (startup), `:145` (periodic sweep), `:178` (retryable registration) |
| 5b | Reconcile accessor absent / raises / non-numeric | Volume truth `None` ⇒ UNKNOWN, fail-closed pending (never 0.0) | 882bb953 | `ladder.py:1076-1085`; pin `tests/test_per_tick_position_read_unknown.py:193` `test_pin_stale_closed_state_cannot_suppress_unknown_reads` |
| 6 | Stale persisted ladder state larger than live broker volume (restart ×100 unit drift) | Oversized close REFUSED at the broker send seam — nothing sent, symbol passed or not; restart-straddling read of the same position returns identical lots | 8686af0e | `broker_order_state.py:591-595` ("refused: close exceeds position"); tests `tests/test_ladder_volume_units_after_restart.py:101,113` (refusals), `:221` (identical lots) |
| 7 | Engine self-stop (roster mode) | Hard exit 3 = RESTART-INTENDED; systemd `Restart=on-failure` fires the restart (SIGTERM stays 0) | 6f233b97 | `run_wave5_paper_demo.py:636` (`EXIT_RESTART_INTENDED_SELF_STOP = 3`), `:689`; tests `tests/unit/forex_bot/test_run_wave5_paper_demo_selfstop_exit.py:60,194,217` |
| 8 | SL remediation with no price reference / default ledger absent | Typed fail-closed refusal — never a bare exception; watchdog implicit-default-ledger-absent alerts and exits 5 | a10f24b3 | `remediate_position_sl.py:157,170` (typed refusals); `position_sl_watchdog.py:17-22` (exit lattice); tests `tests/unit/scripts/test_safety_scripts_fail_closed.py:101,238,280` |
| 9 | SL watchdog on slot B / named-account ledger | Both ledgers covered; naked account-B position alerts and names the account | 70d0e67d | `position_sl_watchdog.py:3` (multi-account ledgers); test `tests/test_position_sl_watchdog.py:227` `test_account_b_naked_position_alerts_and_names_account` |

Notes: slot exit-code contract (0 clean, 1 duplicate lock, 2
human-required, 3 transient) lives in the headers of
`ayumi-demo-roster.service` / `ayumi-demo-roster@.service` in this
directory; the host-only boot-retry drop-in drift is tracked in the
per-slot EFFECTIVE table on this card's PR.
