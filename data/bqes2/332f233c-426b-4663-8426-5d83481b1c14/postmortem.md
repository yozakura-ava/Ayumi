# Build postmortem

- Root cause: `_check_connection_health` required a `state_manager` in
  `forward_test_engine.py:6592-6603`, but the live `BrokerSpotFeed` uses broker
  IPC and has no cTrader `ConnectionStateManager`; fresh `_on_tick` callbacks
  still updated aggregate and per-symbol timestamps at lines 3812-3850.
- Fix: direct OpenAPI feeds retain CONNECTED/AUTHENTICATED gating; broker IPC
  feeds use `is_running`, `is_connected`, and explicit `_connection_failed`.
  Per-symbol freshness remains any-pair healthy / all-pairs stale reconnect,
  and healthy state resets the breaker.
- Tests: `test_real_feed_state_manager_subscribe_auth_tick_sequence_is_healthy`
  drives CONNECTING → CONNECTED → APP_AUTHENTICATING → ACCT_AUTHENTICATING →
  AUTHENTICATED → SUBSCRIBING → AUTHENTICATED. `test_recorded_multi_pair_stream_any_fresh_pair_is_healthy_but_dead_socket_reconnects`
  feeds EURUSD ticks with quiet GBPUSD and then explicit socket failure.
- Verification: targeted scope produced 9 passed in 3.81s. Full suite was not run
  (Craig-gated). No push, merge, deploy, broker socket, or live-tree access.

---BUILD-METADATA---
card_id: 332f233c-426b-4663-8426-5d83481b1c14
skills_used: [workboard-management, targeted-tests, bqes-sh]
tools_used: [git, rg, journalctl, scripts/run_test_scope.sh, validate_postmortem.py]
models_used: [openai-codex]
review_rounds: 0
issues_found: {r1: {critical: 0, high: 0, medium: 0, low: 0}}
total_issues: 0
test_status: pass
time_started: "2026-12-14T00:00:00Z"
time_completed: "2026-12-14T00:00:00Z"
integration_points_touched: 1
---END-METADATA---
