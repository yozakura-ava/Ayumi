# Strategy Lifecycle States — v1

**Date:** 2026-10-25 · **Part of:** Phase-3 C3 (ava-team-efficiency v1.0.1, REQ ate-9)
**Design:** File-based v1. The experiment ledger (`data/research/experiment_ledger.jsonl`) is the event source; this doc + `strategy-registry.md` are the derived view. No dashboards (deferred).

## State Machine

```
hypothesis → spec → impl → backtest → oos → walk_forward → paper → qualified
    \_________\________\_______\________\______\______________/
                  ↘ any state → REJECTED (terminal)
```

| State | Meaning | Entry evidence required |
|---|---|---|
| `hypothesis` | Written up in `docs/edges/*-hypothesis.md`; no executable yet | hypothesis doc |
| `spec` | Parameters, pairs, targets defined; implementation planned | hypothesis + config/param table |
| `impl` | Strategy code exists; not yet backtested at scale | strategy source path |
| `backtest` | In-sample backtest results exist (any harness) | result artifact (json/md) |
| `oos` | Out-of-sample window(s) evaluated | OOS artifact |
| `walk_forward` | Multi-window walk-forward or DSR-tested | WF/DSR report |
| `paper` | Running in forward-test/paper harness | forward-test run log/report |
| `qualified` | Cleared FTMO qualification bar (PF, DD, frequency) on current code | qualification artifact — none yet |
| `rejected` | Terminal. Falsified, deprecated, or failed a gate | rejection evidence (see `rejected-index.md`) |

Rules:
- A strategy may be re-entered into `impl`/`backtest` from `rejected` **only** via a new hypothesis doc revision (old doc is immutable).
- Live-pause (e.g. SRMR+ 2026-10-24) does **not** demote a state; the registry notes it.
- Every registry state assignment must cite an artifact path (evidence-verified-profile pattern).
