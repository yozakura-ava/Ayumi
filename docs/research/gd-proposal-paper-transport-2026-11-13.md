# G-D: proposal → paper transport — verified inventory + concrete proposed path (REWORK r2)

Card: bea00502-32ac-4b60-8e21-0c146a7b350f (research followup to 3b697ec3)
Date: 2026-11-13. Base: main @ e8e0fe3b. REWORK r2 of e2291f1a per Rin verdicts (r1 + r2).
RESEARCH ONLY — nothing applied.
Source: docs/research/ayumi-phase0-gap-audit-2026-11-10.md, gap #7 / G-D
(audit line 75: "no proposal→paper transport exists at all — … no path
artifact … between a qualifying proposal and a forward run").

Classification key (single key, used for every item below):
- EXISTS-AND-WIRED: present AND consumed on the path end-to-end.
- EXISTS-BUT-UNWIRED: present, but not connected to the next stage.
- DOES-NOT-EXIST: not present on the checked-out tree.

## 1. Verified inventory of gap-#7 items

### 1.1 The five config/paper_ftmo_*.yaml files — premise claim is PARTLY STALE

The audit's witness ("strategies: reads '(none qualified — honest empty
field)'") is true of exactly ONE of the five files. Actual field values
(verified 2026-11-13 on e8e0fe3b):

| file | `qualified_candidates` (line) | `strategies:` content | selection mechanism |
|---|---|---|---|
| config/paper_ftmo_1step.yaml | 0 (line 22) | empty scaffold: line 29 `strategies:` + line 30 comment `# (none qualified — honest empty field; config kept as scaffold)` | per-strategy `enabled:` flag (none present) |
| config/paper_ftmo_1step_wave3.yaml | 6 (line 22) | 6 entries, all `enabled: false` | per-strategy `enabled:` flag |
| config/paper_ftmo_1step_wave5.yaml | 5 (line 22) | 5 entries, ALL `enabled: true` (lines 31/38/45/52/59, "enabled per Ava authorization 2026-11-02 … demo only") | per-strategy `enabled:` flag |
| config/paper_ftmo_1step_wave5_random.yaml | 6 (line 22) | 6 entries, all `enabled: false` | per-strategy `enabled:` flag |
| config/paper_ftmo_fx-eurusd-kz-seed20261103b.yaml | 6 (line 24) | 6 entries; `kz-trend-m5-kzb20261103b-100` has `enabled: true` (line 33, "card 1225a417: first qualifier enabled per owner paper authorization"); 5 disabled | per-strategy `enabled:` flag |

Classification: EXISTS-AND-WIRED. The configs are both a live format AND a
consumed transport input: src/forex_bot/run_paper_engine.py loads
paper_ftmo_1step.yaml, paper_ftmo_1step_wave5.yaml and the fx-eurusd file
(see 1.3). This CORRECTS the r1 draft, which called the input
EXISTS-BUT-UNWIRED because its search missed src/forex_bot/.

### 1.2 The producer side — EXISTS-AND-WIRED (as far as config emission)

- scripts/factory/ftmo_paper_stage.py: reads a fanout `run_summary.json`
  (`schema == "fanout_run_summary_v1"`, line 148), applies gates G1–G6
  (lines 63–77 region), and writes a paper config (line 211
  `args.out_config.write_text(...)`; default `DEFAULT_CONFIG = REPO /
  "config" / "paper_ftmo_1step.yaml"` line 54). Qualifying-proposal →
  paper-config generator: EXISTS-AND-WIRED.
- RSI cycle producers scripts/rsi_cycle_runner_stageb.py (emits
  data/rsi/cycle-002-review.json, docstring line 22) and
  scripts/rsi_cycle_runner_stageb_c5.py (emits data/rsi/cycle-005-review.json,
  line 408) emit proposal review JSONs. These proposals are NOT transported
  to paper: no code path connects cycle-00N-review.json to any paper
  config or runner. EXISTS-BUT-UNWIRED (proposal review artifacts exist;
  transport from them DOES-NOT-EXIST).
- The src/forex_bot/hopper/runner.py hopper (lines 255–290) chains fanout →
  ftmo_paper_stage.py (writing `paper_ftmo_{wave_id}.yaml`) → optuna →
  demo invocation: the producer is also wired INTO an automated pipeline.

### 1.3 The consumer side — a staged-config consumer EXISTS (dry-run only)

CORRECTION of r1 (CRITICAL-1): the r1 draft said "no runner script
references any paper_ftmo config" because its scoped grep covered only
scripts/ and config/. Re-run with src/forex_bot/ included — verbatim
output, 2026-11-13, worktree @ e2291f1a:

```
$ grep -rln "paper_ftmo" scripts/ config/ src/forex_bot/
scripts/factory/ftmo_paper_stage.py
config/paper_mvp.yaml
config/paper_ftmo_fx-eurusd-kz-seed20261103b.yaml
src/forex_bot/run_wave5_paper_demo.py
src/forex_bot/hopper/runner.py
src/forex_bot/run_paper_engine.py
```

The consumer chain, verified by reading the files (nothing executed):

- src/forex_bot/run_paper_engine.py (invocation shim for
  run_wave5_paper_demo, per its own header): `CONFIGS =
  [config/paper_ftmo_1step.yaml, config/paper_ftmo_1step_wave5.yaml]`
  (lines 55–59); `KZ_CONFIG =
  config/paper_ftmo_fx-eurusd-kz-seed20261103b.yaml` (line 69).
  `_enabled_candidates()` (≈lines 102–112) yaml-loads each config and
  collects every `strategies:` entry with `enabled:` truthy.
  `_build_strategies()` (≈lines 115–175) maps candidate-id families
  (killzone-mom / kz-adx / dc-rsi / sq-vol) to live strategy classes;
  `_parse_killzone_id()` / `_parse_kztrend_id()` (≈line 180+) map the ids,
  kz-trend ids resolving via the candidate artifact json (params +
  geometry) to TrendAlignedKillzoneStrategy, with unknown-family skip
  logging.
- src/forex_bot/hopper/runner.py:290 invokes it as
  `python -m forex_bot.run_wave5_paper_demo --dry-run`. No live
  (non-dry-run) paper launch path was found; `--dry-run` is the only
  invocation.
- The scripts/ table from r1 still stands for the scripts/ scope: none of
  scripts/launch_forward_test*.py, run_90day_forward_validation.py,
  run_5window_walkforward.py, run_blend_walkforward_for_dsr.py, the sweep
  walkers, or crypto_paper_trading_7day.py reads a paper_ftmo yaml (they
  use hard-coded strategy sets; e.g. launch_forward_test_preloaded.py:91,
  launch_blend_forward_test.py:1689 STRATEGY_TIMEFRAMES).

Classification: staged-config consumer EXISTS-AND-WIRED — but DRY-RUN
ONLY. The genuine G-D gap is materially NARROWER than r1 reported: not a
missing consumer, but (i) no live paper launch path from a staged config,
(ii) no selector for WHICH staged config in the scripts/-side launchers,
(iii) risk-block → risk_guard wiring is PARTIAL: wired for the KZ/EURUSD
engine only; the XAUUSD engine uses hard-coded FTMO defaults instead of
its staged config's risk block (see P6). The inherited audit
wording "no forward runner config wired to strategies" is stale in a way
r1 did not detect; the wired runner exists (dry-run only).

### 1.4 The ledger — premise claim WRONG-SHAPED

`data/research/experiment_ledger.jsonl` DOES NOT EXIST. Actual
data/research/ listing (2026-11-13, worktree): `c1_pilot_2026-10-25.md`,
`experiment_ledger_reconcile_20261025T150630Z.txt`,
`experiment_ledger_reconcile_20261025T150719Z.txt`. The audit's
"grep 'paper' in experiment_ledger.jsonl → 0 hits" was measured against a
path that is not present on current main. The two reconcile .txt files are
the only ledger traces in the worktree.
Classification: a readable experiment ledger DOES-NOT-EXIST at the cited
path; paper-loop evidence in it is therefore UNVERIFIABLE, not "0 hits".
(The duckdb question is resolved in §3.)

### 1.5 The runbook — DOES-NOT-EXIST

docs/ops/ holds exactly: deadline-contract.md, metric-audit.md,
watchdog-crash-recovery-test.md. No proposal→paper transport runbook.
Classification: DOES-NOT-EXIST.

### 1.6 Paper loop output evidence

data/rsi/ holds cycle-001..005 review JSONs, cycle-log.jsonl and the
verify-e1/e2/e3 files; no forward/paper run output. Consistent with gap #7
"pipeline never fired" — UNCHANGED.

## 2. Concrete proposed proposal→paper transport path (rewritten per HIGH-1)

r1 proposed "build a loader" (P5) as PROPOSED-NEW. That is wrong: the
loader largely already exists (run_paper_engine.py `_enabled_candidates` +
`_build_strategies`). The proposal is now "extend the existing consumer
with a live launch path". Every element labelled; NOTHING applied.

| # | element | status | target file (class) |
|---|---|---|---|
| P1 | Qualifying-proposal artifact: `config/paper_ftmo_*.yaml`, `strategies:` map with per-strategy `enabled:` flag, written by scripts/factory/ftmo_paper_stage.py from a `fanout_run_summary_v1` summary | EXISTING-TODAY | n/a (config, exists) |
| P2 | Proposal source feeding the artifact: `data/bqes2/<run>/run_summary.json` via ftmo_paper_stage gates G1–G6; hopper runner stages the same configs automatically | EXISTING-TODAY | n/a (code, exists) |
| P3 | Existing staged-config consumer: run_paper_engine.py `_enabled_candidates()` / `_build_strategies()` load the staged yaml and build live strategy objects | EXISTING-TODAY | src/forex_bot/run_paper_engine.py (code, exists) |
| P4 | Non-dry-run launch path: the only existing invocation is hopper runner.py:290 `python -m forex_bot.run_wave5_paper_demo --dry-run`; add an owner-gated live paper launch (entrypoint/flag, telemetry, kill switch) | PROPOSED-NEW | src/forex_bot/run_wave5_paper_demo.py / run_paper_engine.py live-mode flag + new launch wrapper (code); hopper runner.py stays dry-run unless extended |
| P5 | Config selector: `--paper-config <path>` in the scripts/-side launcher naming WHICH staged file to run, e.g. config/paper_ftmo_fx-eurusd-kz-seed20261103b.yaml, mapped to the run_paper_engine consumer (or a reconfigured CONFIGS list) | PROPOSED-NEW | scripts/launch_blend_forward_test.py new arg (code) or a paper-launch wrapper consuming run_paper_engine with a selectable config (code); no yaml schema change |
| P6 | Risk wiring: staged file's `risk:` block feeding the cTrader `risk_guard` FTMOConfig. WIRED for the KZ/EURUSD engine: run_paper_engine.py:235 `_ftmo_from_yaml()` reads the staged config's `risk:` block into FTMOConfig and it is used at line 305 (`_make_engine(..., ftmo=_ftmo_from_yaml(KZ_CONFIG))`). RESIDUAL GAP: the XAUUSD engine (run_paper_engine.py:~300-302, `if strategies:` branch, `SYMBOL`) passes no `ftmo`, so `_make_engine` falls into its `if ftmo is None:` branch (lines ~267-273) and uses hard-coded equivalent defaults (daily_loss_limit_pct=0.03, total_drawdown_limit_pct=0.10, max_trades_per_day=4, max_positions=2, min_risk_reward=0.0) instead of reading its staged config's `risk:` block. Fix = pass `ftmo=_ftmo_from_yaml(CONFIG)` there too | EXISTS-AND-WIRED for KZ/EURUSD; EXISTS-BUT-UNWIRED (hard-coded defaults) for XAUUSD | src/forex_bot/run_paper_engine.py:~300-302 (call site); helpers exist: `_ftmo_from_yaml` (line 235), config contract EXISTS-TODAY (risk_guard in src adapters.ctrader.risk_guard) |
| P7 | Runbook: pre-flight (dry-run first, enabled-flag review, owner authorization), live launch, telemetry/DD re-verify, kill criteria, artifact logging | PROPOSED-NEW | docs/ops/paper-transport-runbook.md (docs) |
| P8 | Post-run ledger entry location | PROPOSED-NEW | docs/ops/paper-transport-runbook.md §logging prescribing data/research/ ledger path (docs; data file created only by a future run — data class) |

End-to-end proposed path: fanout run_summary.json (P2, exists) →
ftmo_paper_stage.py gates → config/paper_ftmo_*.yaml enabled:true (P1,
exists) → run_paper_engine consumer (P3, exists, dry-run today) →
non-dry-run launch path (P4, proposed) + `--paper-config` selector (P5,
proposed) → risk block feeds risk_guard: already wired for KZ/EURUSD
(P6, exists), extend the same `_ftmo_from_yaml` wiring to the XAUUSD
engine → paper forward run per runbook (P7) → ledger entry (P8).
Minimal transport = P4 (+P5 for config choice); the P6 XAUUSD one-line
wiring fix rides along; P7–P8 make it auditable.

## 3. Not verified / uncertainty (restated per HIGH-2 and duckdb check)

- DUCKDB — CORRECTED: the dispatch note's duckdb snapshots DO exist, but on
  the ORIGINAL repo checkout, not this worktree. Listing of
  /home/<user>/projects/Ayumi/data/research/ (2026-11-13): research.duckdb,
  research.duckdb.pre-xeon-import, research_20261109_063333.duckdb,
  research_20261110_063335.duckdb, research_20261111_063335.duckdb — plus the
  same three ledger files as the worktree. r1's "not reproducible from the
  worktree" was accurate for the worktree only; the snapshots exist on the
  main checkout.
- Name→class mapping — RESTATED: the enabled-name→strategy-class mapping IS
  implemented in code (run_paper_engine.py `_build_strategies()` family
  branches for killzone-mom / kz-adx / dc-rsi / sq-vol, `_parse_killzone_id`,
  `_parse_kztrend_id`, with unknown-family skip logging). It is NOT an open
  "may require a mapping table" question. Residual uncertainty is narrower:
  (a) whether the blend launcher's registry names (launch_blend_forward_test.py
  lines 72–93 / 1689) align with those engine classes, and (b) whether the
  enabled wave5 (XAUUSD) and fx-eurusd kz-trend candidates are actually
  exercised by the current dry-run path at runtime (config files exist;
  nothing was executed, HR5/HR50).
- P6 risk wiring — CORRECTED in r2 (was wrongly listed as UNVERIFIED): the
  wiring IS implemented for the KZ/EURUSD engine (run_paper_engine.py:235
  `_ftmo_from_yaml`, used at line 305). The real residual gap is narrow:
  the XAUUSD engine passes no `ftmo` (run_paper_engine.py:~300-302) and
  gets hard-coded defaults (lines ~267-273) rather than its staged
  config's risk block. Whether the hard-coded defaults match every staged
  wave5 file's risk values was not diffed per-file; only equivalence to
  the 1-Step baseline values was read.
- Whether an actual live paper session was ever run against the fx-eurusd
  enabled strategy (card 1225a417) could not be established from the six
  scoped directories; out-of-repo cTrader state was not inspectable.
- The audit's claim that paper_ftmo_1step.yaml is "dated 2026-11-08" does
  not match the file's own generated header (2026-11-01T23:27:12+00:00);
  not resolved here.

## 4. Checks performed (real output)

- `grep -rln "paper_ftmo" scripts/ config/ src/forex_bot/` → 6 hits
  (verbatim in §1.3), including the three src/forex_bot consumer files r1
  missed. SCOPED to the six named directories only — no repo-root walk.
- Read src/forex_bot/run_paper_engine.py lines 50–200 (CONFIGS 55–59,
  KZ_CONFIG 69, _enabled_candidates, _build_strategies, _parse_kztrend_id)
  and 230–310 (_ftmo_from_yaml 235, _make_engine ftmo-None defaults
  267–273, engine call sites 300–306: XAUUSD without ftmo, KZ/EURUSD with
  `ftmo=_ftmo_from_yaml(KZ_CONFIG)` at 305) and
  src/forex_bot/hopper/runner.py lines 255–300 (ftmo_stage +
  `--dry-run` invocation at line 290; out-config staging at 274/347).
- Read all five config/paper_ftmo_*.yaml; enabled-line numbers quoted in
  §1.1 (wave5 31/38/45/52/59; fx-eurusd line 33).
- scripts/factory/ftmo_paper_stage.py lines 54/148/211; launch_forward_test_
  preloaded.py:91; launch_blend_forward_test.py:1689 — re-confirmed.
- ls data/research/ (worktree AND original checkout /home/<user>/
  projects/Ayumi/data/research/), docs/ops/, data/rsi/.
- git status clean; exactly one file changes vs base (this doc).
- NOTHING executed: no ftmo_paper_stage.py, no runner, no config/data
  change (HR5).

Artifact citations (file:line): config/paper_ftmo_fx-eurusd-kz-seed20261103b.yaml:33;
config/paper_ftmo_1step.yaml:29-30; scripts/factory/ftmo_paper_stage.py:54,148,211;
scripts/launch_blend_forward_test.py:1689; scripts/launch_forward_test_preloaded.py:91;
src/forex_bot/run_paper_engine.py:55-59,69,~102-112,~115-175,~180+,235,267-273,300-306;
src/forex_bot/hopper/runner.py:274,290,347; scripts/rsi_cycle_runner_stageb.py:22;
config/paper_mvp.yaml:5.
