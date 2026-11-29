# Hypothesis / protocol — Seeded random search (wave 5)

- Date: 2026-11-02. Author: Reina (wave-5 expansion, owner directive #3).
- Purpose: explore the confluence families' JOINT parameter+factor space
  beyond hand-tuned coarse grids, reproducibly.
- Mechanism: scripts/factory/random_search.py samples family x TF x
  continuous axis ranges (wider than grid values: ADX 18-30, Donchian
  16-40, MFI floor 45-65) with random.Random(seed); emits a
  runner-compatible grid JSON consumed unchanged by run_fanout --grid.
  Same gauntlet as grid candidates (cost/spread gates, go/no-go, FTMO
  staging, Optuna walk-forward on qualifiers).
- Reproducibility: same seed + n => byte-identical candidate list.
- First run: seed 20261102, n=12.
