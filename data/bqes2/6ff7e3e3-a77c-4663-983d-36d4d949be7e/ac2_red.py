"""AC2 red run: defect alone — main 13eac2e8 run path ignores a row's tp_rr."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path("scripts/factory").resolve()))
sys.path.insert(0, "src")
sys.path.insert(0, "src/forex_bot")
import run_fanout
t = run_fanout.FAMILY_GRIDS_ALL["donchian_rsi_grid_v5"].template_factory()
holder = run_fanout._init_tp_rr_holder(t)          # main: template-only resolution
s = run_fanout._construct_strategy(t, {"donchian_period": 26}, "EURUSD", holder)
print(f"requested(row)=1.5  holder={holder['tp_rr']}  built.config.tp_rr={s.config.tp_rr}")
if s.config.tp_rr != 1.5:
    print("FAIL: row tp_rr ignored — built strategy does not trade 1.5R")
