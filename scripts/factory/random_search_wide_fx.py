#!/usr/bin/env python3
"""Wide FX re-seed generator (card 7c6f6d9a).

Samples the JOINT space of ALL catalog families (wave-5 confluence
families + template-library v1/v2 families), with continuous axis
bounds WIDER than every coarse grid, restricted to M15/M5 (FX deep
data availability). Emits runner-compatible per-symbol grid JSONs.
"""
from __future__ import annotations
import argparse, json, random, sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "src"))
sys.path.insert(0, str(_REPO_ROOT / "src" / "forex_bot"))

from forex_bot.factory.templates.catalog import (
    ADMISSION_MIN_BARS, ADMISSION_SOURCE_CARD, WF_WINDOWS, FAMILY_GRIDS,
)
from forex_bot.factory.templates.catalog_wave5 import FAMILY_GRIDS_WAVE5

FAMILY_GRIDS_ALL = {**FAMILY_GRIDS, **FAMILY_GRIDS_WAVE5}
ALLOWED_TFS = ("M15", "M5")

# Wider-than-coarse continuous bounds per axis (superset across families).
RANDOM_AXES = {
    "adx_threshold": (18.0, 32.0),
    "donchian_period": (14, 48),
    "mfi_floor": (42.0, 70.0),
    "entry_near_extreme_pips": (4.0, 16.0),
    "breakout_lookback_bars": (5, 16),
    "htf_ema_period": (24, 100),
    "rsi_long_floor": (48.0, 65.0),
    "mfi_threshold": (52.0, 70.0),
    "bb_std": (1.8, 3.2),
    "bw_percentile": (8.0, 25.0),
}
SPREAD_PIPS = {"EURUSD": 1.0, "GBPUSD": 1.4, "USDJPY": 1.0}


def sample(n: int, seed: int, symbol: str) -> list[dict]:
    rng = random.Random(seed)
    templates = {fid: g.template_factory() for fid, g in FAMILY_GRIDS_ALL.items()}
    seen, out = set(), []
    family_ids = sorted(FAMILY_GRIDS_ALL)
    tries = 0
    # Guaranteed one cell per family first, then uniform random over the joint space.
    family_plan = list(family_ids) + [rng.choice(family_ids) for _ in range(max(0, n - len(family_ids)))]
    while len(out) < n and tries < n * 200:
        tries += 1
        fid = family_plan[len(out)] if len(out) < len(family_plan) else rng.choice(family_ids)
        grid = FAMILY_GRIDS_ALL[fid]
        tf = rng.choice(ALLOWED_TFS)
        params = {}
        for axis in grid.axes:
            lo, hi = RANDOM_AXES[axis]
            if isinstance(grid.axes[axis][0], int):
                params[axis] = int(round(rng.uniform(lo, hi)))
            else:
                params[axis] = round(rng.uniform(lo, hi), 1)
        key = (fid, tf, tuple(sorted(params.items())))
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "candidate_id": f"{grid.family_slug}-{tf.lower()}-wide{seed}-{len(out):02d}",
            "family": fid,
            "family_slug": grid.family_slug,
            "timeframe": tf,
            "params": params,
            "geometry": dict(templates[fid].geometry),
            "anchor_strategy": templates[fid].anchor_strategy,
            "admission": {
                "min_bars": ADMISSION_MIN_BARS[tf],
                "gated": tf == "M5",
                "source_card": ADMISSION_SOURCE_CARD,
            },
        })
    if len(out) < n:
        raise ValueError(f"space exhausted: {len(out)}/{n}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=16)
    ap.add_argument("--seed", type=int, default=20261103)
    args = ap.parse_args()
    for symbol in ("EURUSD", "GBPUSD", "USDJPY"):
        cands = sample(args.n, args.seed, symbol)
        catalog = {
            "version": f"wide_fx_reseed_seed{args.seed}",
            "symbol": symbol,
            "grid_math": {
                "bounding_rule": (
                    "seeded random search over ALL catalog families "
                    "(template-library v1/v2 + wave-5 confluence), continuous "
                    "axes wider than every coarse grid, M15/M5 only (FX deep "
                    "data availability), deduplicated, reproducible from seed"
                ),
                "seed": args.seed,
                "sampled_axes": {k: list(v) for k, v in RANDOM_AXES.items()},
                "family_count": len(FAMILY_GRIDS_ALL),
                "candidate_count": len(cands),
                "candidate_count_band": None,
                "distinct_config_count": len(cands),
                "duplicate_configs_dropped": 0,
                "unique_configs_enforced": True,
                "walk_forward_windows": WF_WINDOWS,
                "total_trials": len(cands) * WF_WINDOWS,
                "trial_budget_ceiling": None,
                "spread_profile_pips": SPREAD_PIPS[symbol],
            },
            "admission_rules": {
                "min_bars_by_timeframe": dict(ADMISSION_MIN_BARS),
                "source_card": ADMISSION_SOURCE_CARD,
                "m5_admission_gated": True,
                "enforcement": "runner skips non-qualifying (symbol, TF) fail-loud",
            },
            "candidates": cands,
        }
        out = _REPO_ROOT / "data" / "hopper-queue" / "grids" / f"fx_{symbol.lower()}_wide_seed{args.seed}_grid.json"
        out.write_text(json.dumps(catalog, indent=2) + "\n")
        fams = sorted({c["family_slug"] for c in cands})
        print(f"{symbol}: {len(cands)} candidates, families={fams} -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
