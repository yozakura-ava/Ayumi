"""Wave-7 catalog — HTF-alignment generation batch (card 48006252).

XAUUSD M15 only, two families (kz-adx-htf, dc-rsi-htf), full 3x3 grid
on the (baseline axis x htf_ema_period) product = 9 candidates per
family, 18 total.  Same deterministic pure-emission contract as the
wave-5 catalog; families are declared as FamilyGrid rows so both grid
consumers (run_fanout, optuna_walkforward) resolve them through the
same merged lookup as waves 1-6.
"""

from __future__ import annotations

import itertools
from typing import Any

from forex_bot.factory.templates.catalog import (
    ADMISSION_MIN_BARS,
    ADMISSION_SOURCE_CARD,
    FAMILY_GRIDS,
    FamilyGrid,
    _coarse_values,
    _format_param,
)
from forex_bot.factory.templates.catalog_wave5 import FAMILY_GRIDS_WAVE5
from forex_bot.factory.templates.catalog_wave6 import FAMILY_GRIDS_WAVE6
from forex_bot.factory.templates.confluence_htf_grids import (
    DonchianRsiHtfGridTemplate,
    KillzoneAdxHtfGridTemplate,
)

FAMILY_GRIDS_WAVE7: dict[str, FamilyGrid] = {
    "killzone_adx_htf_grid_v7": FamilyGrid(
        template_factory=KillzoneAdxHtfGridTemplate,
        axes={"adx_threshold": (20.0, 23.0, 26.0), "htf_ema_period": (30, 50, 80)},
        family_slug="kz-adx-htf",
        axis_abbrevs=("adx", "htf"),
        timeframes=("M15",),
    ),
    "donchian_rsi_htf_grid_v7": FamilyGrid(
        template_factory=DonchianRsiHtfGridTemplate,
        axes={"donchian_period": (20, 26, 32), "htf_ema_period": (30, 50, 80)},
        family_slug="dc-rsi-htf",
        axis_abbrevs=("dc", "htf"),
        timeframes=("M15",),
    ),
}


def all_family_grids() -> dict[str, FamilyGrid]:
    """Canonical + wave5 + wave6 + wave7 merged family lookup."""
    return {**FAMILY_GRIDS, **FAMILY_GRIDS_WAVE5, **FAMILY_GRIDS_WAVE6, **FAMILY_GRIDS_WAVE7}


def build_wave7_catalog() -> dict[str, Any]:
    """Emit the wave-7 HTF-alignment candidate list (deterministic, pure)."""
    candidates: list[dict[str, Any]] = []
    for family_id, grid in FAMILY_GRIDS_WAVE7.items():
        template = grid.template_factory()
        for timeframe in grid.timeframes:
            axes = {
                name: _coarse_values(values, timeframe)
                for name, values in grid.axes.items()
            }
            for combo in itertools.product(*axes.values()):
                params = dict(zip(axes, combo, strict=True))
                tail = "-".join(
                    f"{abbrev}{_format_param(value)}"
                    for abbrev, value in zip(grid.axis_abbrevs, combo, strict=True)
                )
                candidate_id = f"{grid.family_slug}-{timeframe.lower()}-{tail}"
                candidates.append(
                    {
                        "candidate_id": candidate_id,
                        "family": family_id,
                        "family_slug": grid.family_slug,
                        "timeframe": timeframe,
                        "params": params,
                        "geometry": dict(template.geometry),
                        "anchor_strategy": template.anchor_strategy,
                        "admission": {
                            "min_bars": ADMISSION_MIN_BARS[timeframe],
                            "gated": False,
                            "source_card": ADMISSION_SOURCE_CARD,
                        },
                    }
                )
    ids = [c["candidate_id"] for c in candidates]
    if len(ids) != len(set(ids)):
        raise ValueError("wave-7 candidate id collision")
    return {
        "version": "htf_alignment_batch_seed20261119_v1",
        "symbol": "XAUUSD",
        "grid_math": {
            "bounding_rule": (
                "full 3x3 product grid per family over (wave-5 baseline axis "
                "x htf_ema_period), M15 only; deterministic, seed-free"
            ),
            "family_count": len(FAMILY_GRIDS_WAVE7),
            "per_family_timeframes": {
                fid: list(g.timeframes) for fid, g in FAMILY_GRIDS_WAVE7.items()
            },
            "candidates_per_family": {
                fid: 9 for fid in FAMILY_GRIDS_WAVE7
            },
            "candidate_count": len(candidates),
            "distinct_config_count": len(candidates),
            "duplicate_configs_dropped": 0,
            "unique_configs_enforced": True,
            "walk_forward_windows": 5,
            "total_trials": len(candidates) * 5,
            "trial_budget_ceiling": None,
        },
        "admission_rules": {
            "min_bars_by_timeframe": {"M15": ADMISSION_MIN_BARS["M15"]},
            "source_card": ADMISSION_SOURCE_CARD,
            "m5_admission_gated": True,
            "enforcement": "runner skips non-qualifying (symbol, TF) fail-loud",
        },
        "candidates": candidates,
    }
