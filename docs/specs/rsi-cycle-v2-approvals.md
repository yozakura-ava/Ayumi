# rsi-cycle-v2 — Approval States (GEN-2-7 ledger)

Append-only record of the three distinct approval states. Production approval is NEVER implied by either of the others.

```yaml
spec_approval:
  approved_by: owner
  at: 2026-11-23T17:17:00Z
  spec_version: 1.1.0
  spec_path: docs/specs/ayumi-rsi-cycle-v2-1.1.0.md
  scope: "Full spec INCLUDING RSI2-10 baseline anchor set (8 recorded cells, 0-tolerance per cycle) — converts the last inferred-origin requirement to owner-approved."
  witness: "webchat session agent:ava:dashboard:dbac7c47, owner message 17:17Z: 'I approve the spec & authorize the factory entry'"
  expiry_rule: "Any spec change produces a new version; this approval expires until re-confirmed on that version."

implementation_auth:
  authorized_by: owner
  at: 2026-11-23T17:17:00Z
  scope: "STAGED entry per Ava's recommendation (restated in the same approval message thread; owner approved factory entry without selecting an alternative): B0 (coverage audit) + B1 (per-trade emission + replay + TFT) dispatch now; B2+ dispatch re-gated on the B0 coverage receipt. RSI2-12 roster freeze holds until first v2 cycle report. Tier C (B7) additionally requires Owner data-source approval at dispatch."
  witness: "same message as spec_approval"

production_approval:
  granted: false
  note: "Separate explicit ask at ship time. Never implied."
```

```yaml
adjudication_wave3_gate_2026-11-25:
  ruling: "B4 pilot-fail re-scope authority: AVA under Program 6 (Owner 2026-11-24 23:13Z, demo stage). SILENT DROP NEVER ALLOWED (spec absolute). Beyond-spec-envelope -> Owner (examples: changing go/no-go thresholds, dropping the lens program, scope/size growth past the approved envelope). In-envelope -> Ava (pilot data windows within exclusion discipline, adapter contract details, re-run mechanics). Outcome surfaces to Owner at the next natural beat."
  resolves: "spec RSI2-8/B4 row 'pilot fail -> re-scope with Owner' (approved 2026-11-23) vs Program 6 demo-stage authority (granted 2026-11-24, later) — resolved in writing BEFORE the pilot runs, per council H3 wave-3 gate condition (Mika/Emi)"
  evidence: "council tally /home/<user>/.openclaw/workspace/data/council/reviews/wave3-b6-b4-tally-2026-11-25.md (workspace repo); card 385e6261-5184-4208-90b3-3a7eff629200 comments (council amendments rounds 1-2)"
  recorded_by: ava
  at: 2026-11-25T00:20:00Z
```
