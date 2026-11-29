#!/usr/bin/env python3
"""Seeded random-search grid generator (wave 5, owner directive #3).

Samples the wave-5 confluence families' JOINT parameter+factor space
beyond the hand-tuned coarse grids and emits a runner-compatible grid
JSON (same schema as ``emit_template_grid.py`` output) that
``scripts/factory/run_fanout.py`` consumes unchanged via ``--grid``.

Reproducibility: a fixed ``--seed`` with the same ``--n`` and family set
ALWAYS emits the identical candidate list (``random.Random(seed)``, no
wall-clock, no dict-order dependence beyond Python's stable sort).

Usage:
    PYTHONPATH=src python3 scripts/factory/random_search.py \
        --n 12 --seed 20261102 \
        --out data/factory/random_search_wave5_seed20261102.json
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
# Same shim order as run_fanout.py: src/forex_bot first (the `backtest`
# package lives there), then src — makes the script standalone-correct
# regardless of the caller's PYTHONPATH (card 929ae3b9 smoke).
for _p in (str(_REPO_ROOT / "src" / "forex_bot"), str(_REPO_ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from forex_bot.factory.templates.catalog import (  # noqa: E402
    ADMISSION_MIN_BARS,
    ADMISSION_SOURCE_CARD,
    WF_WINDOWS,
    XAUUSD_SPREAD_PIPS,
)
from forex_bot.factory.templates.catalog_wave5 import (  # noqa: E402
    FAMILY_GRIDS_WAVE5,
    build_wave5_catalog,
)

#: Continuous search bounds per family axis — WIDER than the coarse grid
#: values so random search can land between/beyond hand-tuned cells.
RANDOM_AXES: dict[str, tuple[float, float]] = {
    "adx_threshold": (18.0, 30.0),
    "donchian_period": (16, 40),
    "mfi_floor": (45.0, 65.0),
}

TIMEFRAMES = ("M15", "M5")


def sample_candidates(n: int, seed: int, symbol: str = "XAUUSD",
                      force_tf: str | None = None) -> list[dict]:
    """Draw ``n`` unique seeded candidates from the confluence space.

    Card 929ae3b9: non-XAUUSD symbols embed the symbol in the candidate id
    so per-symbol waves can never collide on ids; XAUUSD keeps the legacy
    format (identical output for identical seed — reproducibility contract).

    Card 211aed5f: ``force_tf`` (e.g. "M30") pins every candidate to one
    timeframe for a single-TF lane grid.  Forcing the TF bypasses the
    per-family ``rng.choice(timeframes)`` draw, so the RNG stream differs
    from an unforced run — reproducible only for identical (seed, force_tf)
    flags, never mixed with the unforced legacy stream.
    """
    if force_tf is not None and force_tf not in ADMISSION_MIN_BARS:
        raise ValueError(
            f"unknown force_tf {force_tf!r}; known: {sorted(ADMISSION_MIN_BARS)}")
    rng = random.Random(seed)  # noqa: S311 — deterministic sampling, not crypto
    templates = {fid: g.template_factory() for fid, g in FAMILY_GRIDS_WAVE5.items()}
    seen: set[tuple[str, str, tuple[tuple[str, Any], ...]]] = set()
    out: list[dict] = []
    family_ids = sorted(FAMILY_GRIDS_WAVE5)
    sym_part = "" if symbol == "XAUUSD" else f"-{symbol.lower()}"
    tries = 0
    while len(out) < n and tries < n * 50:
        tries += 1
        fid = rng.choice(family_ids)
        grid = FAMILY_GRIDS_WAVE5[fid]
        template = templates[fid]
        tf = force_tf or rng.choice(tuple(grid.timeframes))
        params: dict[str, Any] = {}
        for axis in grid.axes:
            lo, hi = RANDOM_AXES[axis]
            if isinstance(grid.axes[axis][0], int) and not isinstance(
                grid.axes[axis][0], bool
            ):
                params[axis] = int(round(rng.uniform(lo, hi)))
            else:
                params[axis] = round(rng.uniform(lo, hi), 1)
        key = (fid, tf, tuple(sorted(params.items())))
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "candidate_id": f"{grid.family_slug}-{tf.lower()}{sym_part}-rnd{seed}-{len(out):02d}",
                "family": fid,
                "family_slug": grid.family_slug,
                "timeframe": tf,
                "params": params,
                "geometry": dict(template.geometry),
                "anchor_strategy": template.anchor_strategy,
                "admission": {
                    "min_bars": ADMISSION_MIN_BARS[tf],
                    "gated": tf == "M5",
                    "source_card": ADMISSION_SOURCE_CARD,
                },
            }
        )
    if len(out) < n:
        raise ValueError(
            f"random search space exhausted: only {len(out)}/{n} unique candidates"
        )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--n", type=int, default=12, help="candidates to sample")
    ap.add_argument("--seed", type=int, default=20261102, help="RNG seed")
    ap.add_argument("--symbol", default="XAUUSD",
                    help="grid symbol (card 929ae3b9); non-XAUUSD embeds the "
                         "symbol in candidate ids")
    ap.add_argument("--spread-profile-pips", type=float, default=None,
                    help="grid metadata spread profile (default: catalog XAUUSD 2.5)")
    ap.add_argument(
        "--out",
        default=str(
            _REPO_ROOT / "data" / "factory" / "random_search_wave5_seed20261102.json"
        ),
    )
    ap.add_argument(
        "--tf",
        default="",
        help="force all candidates onto one timeframe (e.g. M30, card "
             "211aed5f single-TF lane grid); default: per-family draw",
    )
    args = ap.parse_args(argv)
    symbol = args.symbol.strip().upper()
    force_tf = args.tf.strip().upper() or None

    candidates = sample_candidates(args.n, args.seed, symbol, force_tf=force_tf)
    wave5 = build_wave5_catalog()
    catalog = {
        "version": (f"random_search_wave5_{force_tf.lower()}_seed{args.seed}"
                    if force_tf else f"random_search_wave5_seed{args.seed}"),
        "symbol": symbol,
        "grid_math": {
            "bounding_rule": (
                "seeded random search over the wave-5 confluence families' "
                "joint parameter+factor space (RANDOM_AXES bounds), "
                "deduplicated, reproducible from the seed"
            ),
            "seed": args.seed,
            "sampled_axes": {
                k: list(v) for k, v in RANDOM_AXES.items()
            },
            "family_count": len(FAMILY_GRIDS_WAVE5),
            "candidate_count": len(candidates),
            "candidate_count_band": None,
            "distinct_config_count": len(candidates),
            "duplicate_configs_dropped": 0,
            "unique_configs_enforced": True,
            "walk_forward_windows": WF_WINDOWS,
            "total_trials": len(candidates) * WF_WINDOWS,
            "trial_budget_ceiling": None,
            "spread_profile_pips": (args.spread_profile_pips
                                    if args.spread_profile_pips is not None
                                    else XAUUSD_SPREAD_PIPS),
        },
        "admission_rules": wave5["admission_rules"],
        "candidates": candidates,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(catalog, indent=2, sort_keys=False) + "\n")
    print(
        f"random-search grid: {len(candidates)} candidates "
        f"(seed {args.seed}) -> {out}"
    )
    for c in candidates:
        print(f"  {c['candidate_id']}: {c['family']} {c['timeframe']} {c['params']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
