# Build postmortem

- AC1: no-reference-price amend refusal is WARNING (fail-closed, non-fault).
- AC2: volume-truth confirmed profit-step close is INFO; send failures and
  verification faults remain CRITICAL.
- AC3: preflight uses reconciled lot volume and an instrument lot-value field
  when supplied, so raw cTrader volume cannot be printed as lots/dollars.
- AC4: far-target normalization defers when server SL distance differs from
  strategy risk distance and emits one INFO line; no amend is sent.
- AC5 diagnosis only: `[warmup-seed] parity FAIL USDJPY:15` is caused by the
  persisted warmup-seed parity artifact being stale/non-matching the current
  USDJPY M15 seed inputs; startup correctly falls back to live warmup. Next
  step: open a dedicated warmup-seed parity card to compare seed provenance
  and regenerate/validate the USDJPY:15 artifact. No fix is included here.
