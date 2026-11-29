"""Card 2079fe09 — wave-7 HTF-alignment family landing (batch 48006252).

Scoped: the family code loads, the wave-7 catalog emits the full grid
deterministically, and the merged family lookups that the grid consumers
use (catalog_wave6.all_family_grids lazy merge, catalog_wave7 explicit
merge, run_fanout FAMILY_GRIDS_ALL) resolve the new families. No
network, no writes under repo data/.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(REPO_ROOT / "src" / "forex_bot"), str(REPO_ROOT / "src"), str(REPO_ROOT / "scripts" / "factory")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from forex_bot.factory.templates.catalog_wave5 import (  # noqa: E402
    FAMILY_GRIDS_WAVE5,
)
from forex_bot.factory.templates.catalog_wave6 import (  # noqa: E402
    FAMILY_GRIDS_WAVE6,
    all_family_grids,
)
from forex_bot.factory.templates.catalog_wave7 import (  # noqa: E402
    FAMILY_GRIDS_WAVE7,
    build_wave7_catalog,
)
from forex_bot.factory.templates.strategies_htf import (  # noqa: E402
    DonchianRsiHtfAlignedStrategy,
    KillzoneAdxHtfAlignedStrategy,
)
from forex_bot.factory.templates.strategies_v2 import V2Config  # noqa: E402


def test_wave7_families_declared():
    assert set(FAMILY_GRIDS_WAVE7) == {
        "killzone_adx_htf_grid_v7",
        "donchian_rsi_htf_grid_v7",
    }
    dc = FAMILY_GRIDS_WAVE7["donchian_rsi_htf_grid_v7"]
    assert dc.family_slug == "dc-rsi-htf"
    assert dc.timeframes == ("M15",)
    assert dc.axes == {"donchian_period": (20, 26, 32), "htf_ema_period": (30, 50, 80)}


def test_wave7_catalog_full_grid_deterministic():
    c1 = build_wave7_catalog()
    c2 = build_wave7_catalog()
    assert c1 == c2
    candidates = c1["candidates"]
    assert c1["grid_math"]["candidate_count"] == 18
    assert len(candidates) == 18  # 2 families x 3x3 grid
    ids = {c["candidate_id"] for c in candidates}
    assert len(ids) == 18
    assert "dc-rsi-htf-m15-dc26-htf80" in ids
    target = next(c for c in candidates if c["candidate_id"] == "dc-rsi-htf-m15-dc26-htf80")
    assert target["family"] == "donchian_rsi_htf_grid_v7"
    assert target["params"] == {"donchian_period": 26, "htf_ema_period": 80}
    assert target["timeframe"] == "M15"


def test_strategy_classes_instantiate():
    cfg = V2Config(symbol="XAUUSD")
    dc = DonchianRsiHtfAlignedStrategy(
        cfg, donchian_period=26, htf_ema_period=80
    )
    assert dc.donchian_period == 26
    assert dc.htf_ema_period == 80
    kz = KillzoneAdxHtfAlignedStrategy(cfg, adx_threshold=26.0, htf_ema_period=80)
    assert kz.htf_ema_period == 80


def test_merged_family_lookups_resolve_wave7():
    merged = all_family_grids()
    for key in FAMILY_GRIDS_WAVE7:
        assert key in merged
    # waves 1-6 preserved, no clobbering
    assert len(merged) >= len(FAMILY_GRIDS_WAVE5) + len(FAMILY_GRIDS_WAVE6) + len(FAMILY_GRIDS_WAVE7)


def test_run_fanout_family_grids_all_resolves_wave7():
    import run_fanout  # noqa: E402

    for key in FAMILY_GRIDS_WAVE7:
        assert key in run_fanout.FAMILY_GRIDS_ALL
