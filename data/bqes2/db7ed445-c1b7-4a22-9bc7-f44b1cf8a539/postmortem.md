# Build postmortem — db7ed445

- Scope: ported the read-only ladder startup replay into Ayumi and documented
  the deploy refusal gate. No live state, broker socket, service tree, or Ava
  workspace was touched.
- API re-derived at base `ec400db8`: `LadderController(config, closer,
  amender, persist_hook, positions_accessor, time_fn)`, then `restore()` and
  `reconcile_volumes(..., full_coverage=True)`. Close/amend callbacks are
  recorders only.
- Safety: import/runtime/input failures return exit 2; replay actions or
  warnings return exit 1; clean replay returns exit 0.
- Synthetic proof only: `canary-stdout.txt` records the committed-worktree
  run and its real stdout.
- Retire readiness: the unsafe Ava repair drafts are ready for the
  orchestrator's `.retired-2026-12-14` rename after handoff; no retirement
  action was performed here.
