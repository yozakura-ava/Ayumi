"""Mining core: split enumeration + cohort aggregation + minimums (B2-1, §5).

RSI2-5: "Aggregate TFT outcomes by feature splits; minimum cohort ≥30
trades/split, ≥100/cohort; H1/H2 flag per RSI2-14 definition." Mining is
hypothesis-generation ONLY — this module computes statistics and emits no
side effects; every write decision belongs to profile/intake upstream.

Contract discipline (RSI2-4, B1 exit gate): rows arrive ALREADY validated by
``contract.iter_rows``; the header's per-cohort coverage/exclusion report is
consulted BEFORE any split uses a cohort — a feature group excluded for any
contributing cell of a cohort contributes no splits there (pooled cohorts
inherit the most conservative admissibility of their cells; the contract
fixture demonstrates the required consultation).

Split axes = the 11 categorical derivations in ``PROVENANCE_KEYS``, split on
each observed categorical value of the corresponding feature field
(``entry_hour`` → the 24 hourly values as-is — Q7 ruling: no discretionary
binning; the family-wise correction pays the multiple-testing cost).
Continuous raw values (atr14, rsi14, adx14, …) are reported by B1 but are
NOT split axes. A split = ``(cohort, feature_group, value, direction)`` with
direction ∈ {below, above} derived from ONE two-sided statistic (Welch-style
mean difference vs the cohort complement); the profile classifies by sign.

Cohort unit is configuration (Q1 ruling): ``family-pool`` (default — all
admissible rows of one strategy family across its admissible cells), ``cell``,
or ``symbol``. Cohorts below ``cohort_min_trades`` and splits below
``split_min_trades`` are REPORTED (``below_minimum``), never silent (RSI2-16).

H1/H2 flag (RSI2-14): ``stable`` iff sign(mean_r | H1) == sign(mean_r | H2)
and both halves carry >= split_min_trades rows; ``insufficient-halves`` when
either half is too small; else ``unstable``. Halves use the cohort-level
temporal midpoint boundary from ``partitions.discovery_boundary`` (boundary
trades are H2).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from statistics import median
from typing import Any

from rsi_v2 import contract as C
from rsi_v2 import partitions as P
from rsi_v2.features import PROVENANCE_KEYS

#: split axis (provenance group) -> the row's categorical feature field.
AXIS_VALUE_FIELD = {
    "session": "session",
    "day_of_week": "day_of_week",
    "entry_hour": "entry_hour_utc",
    "atr_tercile": "atr14_tercile",
    "atr_vs_sma20": "atr_regime",
    "spread_percentile": "spread_percentile",
    "htf_alignment": "htf_alignment",
    "vwap255": "vwap255_side",
    "rsi_state": "rsi14_state",
    "adx": "adx14_direction",
    "streak": "streak_length",
}


class MiningError(RuntimeError):
    """Loud mining-input violation (never a silent skip)."""


@dataclass
class MiningConfig:
    cohort_mode: str = "family-pool"       # Q1 ruling default
    cohort_min_trades: int = 100
    split_min_trades: int = 30
    split_axes: tuple[str, ...] = field(default_factory=lambda: tuple(PROVENANCE_KEYS))

    def __post_init__(self) -> None:
        if self.cohort_mode not in ("family-pool", "cell", "symbol"):
            raise MiningError(f"unknown cohort_mode {self.cohort_mode!r}")
        unknown = [a for a in self.split_axes if a not in AXIS_VALUE_FIELD]
        if unknown:
            raise MiningError(
                f"unknown split axes {unknown} — the axis vocabulary is the 11 "
                "PROVENANCE_KEYS derivations (no discretionary new axes)")


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else math.nan


def _sign(x: float) -> int:
    return 1 if x > 0 else (-1 if x < 0 else 0)


def _welch_t(split: list[float], comp: list[float]) -> float | None:
    """Welch t for mean difference; None when not computable (n<2 or zero
    pooled variance in BOTH groups) — reported honestly, never faked."""
    if len(split) < 2 or len(comp) < 2:
        return None
    m1, m2 = _mean(split), _mean(comp)
    v1 = sum((x - m1) ** 2 for x in split) / (len(split) - 1)
    v2 = sum((x - m2) ** 2 for x in comp) / (len(comp) - 1)
    denom = math.sqrt(v1 / len(split) + v2 / len(comp))
    if denom == 0.0:
        return None
    return (m1 - m2) / denom


def pooled_admissible_axes(header: dict[str, Any], cell_ids: list[str],
                           axes: tuple[str, ...]) -> list[str]:
    """Axes admissible for a POOLED cohort: not excluded in ANY contributing
    cell (contract consultation — the conservative inheritance)."""
    excluded: set[str] = set()
    for cell in cell_ids:
        excluded.update(C.excluded_features(header, cell))
    return [a for a in axes if a not in excluded]


def _split_record(cohort: str, axis: str, value: Any, direction: str,
                  split_rows: list[dict[str, Any]], comp_rows: list[dict[str, Any]],
                  boundary, split_min: int,
                  cell_boundaries: dict[str, Any] | None = None) -> dict[str, Any]:
    rs = [r["outcome_r"] for r in split_rows]
    comp_rs = [r["outcome_r"] for r in comp_rows]
    h1_rows = [r for r in split_rows if P.assign_half(r["entry_ts"], boundary) == "H1"]
    h2_rows = [r for r in split_rows if P.assign_half(r["entry_ts"], boundary) == "H2"]
    h1_rs = [r["outcome_r"] for r in h1_rows]
    h2_rs = [r["outcome_r"] for r in h2_rows]
    mean_r = _mean(rs)
    effect_r = mean_r - _mean(comp_rs)
    halves_big_enough = len(h1_rows) >= split_min and len(h2_rows) >= split_min
    if not halves_big_enough:
        flag = "insufficient-halves"
    elif _sign(_mean(h1_rs)) == _sign(_mean(h2_rs)):
        flag = "stable"
    else:
        flag = "unstable"
    cells_out: list[dict[str, Any]] = []
    by_cell: dict[str, list[dict[str, Any]]] = {}
    for r in split_rows:
        by_cell.setdefault(r["cell_id"], []).append(r)
    for cell in sorted(by_cell):
        rows_c = by_cell[cell]
        if cell_boundaries and cell in cell_boundaries:
            b = cell_boundaries[cell]
        else:
            b = boundary
        n_h1_c = sum(1 for r in rows_c if P.assign_half(r["entry_ts"], b) == "H1")
        cells_out.append({"cell": cell, "window": rows_c[0]["window"],
                          "n": len(rows_c), "n_h1": n_h1_c,
                          "n_h2": len(rows_c) - n_h1_c})
    return {
        "cohort": cohort, "feature_group": axis, "value": value,
        "direction": direction,
        "n": len(split_rows), "n_h1": len(h1_rows), "n_h2": len(h2_rows),
        "mean_r": round(mean_r, 6),
        "mean_r_gross": round(_mean([r["outcome_r_gross"] for r in split_rows]), 6),
        "median_r": round(median(rs), 6),
        "effect_r": round(effect_r, 6),
        "win_rate": round(sum(1 for x in rs if x > 0) / len(rs), 6),
        "mfe_r_median": round(median([r["mfe_r"] for r in split_rows]), 6),
        "mae_r_median": round(median([r["mae_r"] for r in split_rows]), 6),
        "h1_h2_flag": flag,
        "h1_mean_r": round(_mean(h1_rs), 6),
        "h2_mean_r": round(_mean(h2_rs), 6),
        "t_stat": (round(t, 6) if (t := _welch_t(rs, comp_rs)) is not None else None),
        "complement_n": len(comp_rows),
        "cells": cells_out,
    }


def value_groups(rows: list[dict[str, Any]], axis: str) -> dict[Any, list[dict[str, Any]]]:
    """Rows of ONE cohort grouped by the axis's categorical feature value.
    Rows whose value is None (blocked provenance) contribute nowhere on the
    axis. Shared by ``aggregate`` and the permutation calibration so both
    walk the split membership IDENTICALLY."""
    field_name = AXIS_VALUE_FIELD[axis]
    out: dict[Any, list[dict[str, Any]]] = {}
    for r in rows:
        v = r["features"].get(field_name)
        if v is None:
            continue
        out.setdefault(v, []).append(r)
    return out


def value_group_map(rows: list[dict[str, Any]],
                    axes: list[str]) -> dict[tuple[str, Any], list[dict[str, Any]]]:
    """{(axis, value): rows} across several axes (calibration helper — the
    identical membership walk mining's aggregate uses)."""
    out: dict[tuple[str, Any], list[dict[str, Any]]] = {}
    for axis in axes:
        for v, grp in value_groups(rows, axis).items():
            out[(axis, v)] = grp
    return out


def aggregate(rows: list[dict[str, Any]], header: dict[str, Any],
              config: MiningConfig | None = None) -> dict[str, Any]:
    """Enumerate splits per cohort under the minimums; pure, deterministic.

    Returns {"splits": [...], "below_minimum": [...], "cohorts": {cohort: n},
    "cohort_boundaries": {cohort: iso}}. Splits are sorted by
    (cohort, feature_group, str(value), direction) for byte-stable order.
    """
    config = config or MiningConfig()

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        r = row["outcome_r"]
        if not isinstance(r, (int, float)) or isinstance(r, bool):
            raise MiningError(
                f"row {row.get('trade_id')!r}: outcome_r {r!r} is not numeric — "
                "refusing to mine non-numeric outcomes (fail-loud, never coerce)")
        grouped.setdefault(P.cohort_key(row, config.cohort_mode), []).append(row)

    splits: list[dict[str, Any]] = []
    below: list[dict[str, Any]] = []
    cohorts_out: dict[str, int] = {}
    boundaries: dict[str, str] = {}

    for cohort in sorted(grouped):
        cohort_rows = grouped[cohort]
        cohorts_out[cohort] = len(cohort_rows)
        cell_ids = sorted({r["cell_id"] for r in cohort_rows})
        entries = [P.parse_ts(r["entry_ts"]) for r in cohort_rows]
        boundary, boundary_iso = P.discovery_boundary(
            min(entries).isoformat(), max(entries).isoformat())
        boundaries[cohort] = boundary_iso

        if len(cohort_rows) < config.cohort_min_trades:
            below.append({"cohort": cohort, "n": len(cohort_rows),
                          "reason": f"cohort < {config.cohort_min_trades} trades "
                                    "— excluded from mining"})
            continue

        # per-cell H1/H2 boundaries (over each cell's OWN entry range within
        # the cohort) for split provenance records
        cell_boundaries: dict[str, Any] = {}
        for cid in cell_ids:
            cell_rows = [r for r in cohort_rows if r["cell_id"] == cid]
            ents = [P.parse_ts(r["entry_ts"]) for r in cell_rows]
            _b, b_iso = P.discovery_boundary(min(ents).isoformat(),
                                             max(ents).isoformat())
            cell_boundaries[cid] = P.parse_ts(b_iso)

        axes = pooled_admissible_axes(header, cell_ids, config.split_axes)
        for axis in config.split_axes:
            if axis not in axes:
                below.append({"cohort": cohort, "feature_group": axis,
                              "reason": "feature excluded per contract coverage "
                                        "report (<80% in a contributing cell) — "
                                        "no splits"})
                continue
            by_value = value_groups(cohort_rows, axis)
            if len(by_value) < 2:
                below.append({"cohort": cohort, "feature_group": axis,
                              "reason": "single observed value — no cohort "
                                        "complement to differ against"})
                continue
            for value in sorted(by_value, key=lambda v: str(v)):
                split_rows = by_value[value]
                if len(split_rows) < config.split_min_trades:
                    below.append({"cohort": cohort, "feature_group": axis,
                                  "value": value, "n": len(split_rows),
                                  "reason": f"split < {config.split_min_trades} "
                                            "trades — not ranked"})
                    continue
                comp_rows = [r for v2, rs2 in by_value.items() if v2 != value
                             for r in rs2]
                # one two-sided statistic; both direction records share the
                # stats — direction labels which anomaly the profile ranks
                rec = _split_record(cohort, axis, value, "below",
                                    split_rows, comp_rows, boundary,
                                    config.split_min_trades, cell_boundaries)
                rec_above = dict(rec)
                rec_above["direction"] = "above"
                splits.append(rec)
                splits.append(rec_above)

    splits.sort(key=lambda s: (s["cohort"], s["feature_group"],
                               str(s["value"]), s["direction"]))
    return {"splits": splits, "below_minimum": below,
            "cohorts": cohorts_out, "cohort_boundaries": boundaries}
