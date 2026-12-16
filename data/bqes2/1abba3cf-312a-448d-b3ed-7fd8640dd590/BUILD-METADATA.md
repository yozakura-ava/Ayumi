# BUILD-METADATA — card 1abba3cf-312a-448d-b3ed-7fd8640dd590 (stop-width probe)

Branch: reina/stop-width-probe-g1
Commits:
- 7c99b62a feat(rsi_v2): stop-width probe driver (card 1abba3cf)
- 06d9c5d8 fix(rsi_v2): stop-width probe — AC4 bar_windows, family-key walk id, baseline first bar 29
- (rework r1) docstring gross-cost fix + artifact geometry cost_model field + this metadata file

Scoped test: bash scripts/run_test_scope.sh tests/rsi_v2/test_stop_width_probe.py
- pre-rework baseline and rework run: 25 passed
- rework r1 run stdout: scoped-test-stdout-rework1.txt (this dir)

Smoke artifact: data/rsi/spot-checks/stop-width-costmodel-rework1.json
(--max-bars 400 spot run; geometry.cost_model present)

DELEG-REF: aa416d80-8099-4037-a474-2e81f605f895
