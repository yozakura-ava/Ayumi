# Cabal Gate Bar — Ratification (RSI v1, Stage A)

- **Date:** 2026-11-10 (Owner, in session — ratifying Ava's recommended option (a))
- **Scope:** Ayumi RSI v1 improvement proposals, all cycles under docs/specs/ayumi-rsi-v1-draft.md until Stage B supersedes.
- **Resolves:** cycle-001 Finding F1 (no ratified Cabal gate bar existed — blocked every RSI merge).

## Ratified merge bar (all must hold, net of FTMO cost model)

1. **Out-of-sample delta expectancy >= +0.10 R** (variant vs its own baseline, same timeframe, disjoint OOS window).
2. **>= 30 out-of-sample trades** on the OOS window.
3. **No regression in OOS profit factor** (dPF >= 0).
4. **Full evidence pack per proposal:** exact parameter diff, IS/OOS windows + bar counts, full metric vector, reproduction command.
5. Proposals whose baseline strategy is research-deprecated (e.g. PF < 0.3 flags) must state so explicitly and cannot be merged on that baseline's strength alone.

## Direction from Owner (2026-11-10, standing for Stage B spec)

Current single-indicator strategy pool is too simple. Stage B proposal generation must move toward:
- **Multi-factor confluence** — signals supported by correlation across multiple indicators/conditions, not one indicator.
- **Expected-move + risk/reward gating** — proposals must model expected price movement if right, and the trade's R:R must clear a minimum worth-risking threshold.

Verdicts henceforth use 'pass/bar-met' or 'block/bar-unmet' (reason stated) instead of 'block/bar-unratified'.
