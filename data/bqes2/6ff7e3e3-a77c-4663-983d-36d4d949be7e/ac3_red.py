"""AC3 red run: main 13eac2e8 — mismatch present, no stop, wrong recording.

holder carries the resolved request 1.5 (what the fixed resolution
produces for a row tp_rr 1.5); main's _construct_strategy has NO check,
silently overwrites the holder with the template-built 1.0 and returns —
the run proceeds and records a tp_rr that was never traded.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path("scripts/factory").resolve()))
sys.path.insert(0, "src")
sys.path.insert(0, "src/forex_bot")
import run_fanout
t = run_fanout.FAMILY_GRIDS_ALL["donchian_rsi_grid_v5"].template_factory()
holder = {"tp_rr": 1.5}  # resolved request (row tp_rr 1.5)
s = run_fanout._construct_strategy(t, {"donchian_period": 26}, "EURUSD", holder)
print(f"requested=1.5  built.config.tp_rr={s.config.tp_rr}  holder now records={holder['tp_rr']}")
if s.config.tp_rr != holder["tp_rr"]:
    print("FAIL: mismatch present and run did NOT stop — recorded tp_rr differs from traded")
