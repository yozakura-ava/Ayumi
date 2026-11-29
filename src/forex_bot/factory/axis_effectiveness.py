"""Definition-time axis-effectiveness validation (wave-2 grid hardening).

Card ``7be928ff-f5a9-44c6-a3df-38c6bffe29bd`` (AC1).  Wave-1 hygiene
(card ``3d75cfd8``) found parameter axes whose variation never changed a
single metric vector: ``srmr`` (``session_range_min_pips``, no-op in ALL
three family cells) and ``srng`` (``min_session_range_pips``, no-op in
two of three cells).  Both were discovered post-hoc, after 51 trials had
already burned budget on dead dimensions.  This module moves the
rejection to grid-definition time.

Semantics are REUSED, not re-invented, from the hygiene tool — one
metric-vector definition, one no-op rule:

* :func:`forex_bot.factory.hygiene_triage.metric_key` — the round-stable
  metric vector ``(mean_sharpe, mean_pf, mean_win_rate, windows_passed,
  total_windows, n_signals)``;
* :func:`forex_bot.factory.hygiene_triage.detect_noop_axes` — an axis is
  no-op in a cell iff every value's metric-key set is the same.

Rule (card AC1): an axis kept in a grid MUST alter the metric vector in
at least one family cell where it varies.  An axis that is no-op in
EVERY cell it varies in is **rejected** at definition time.  An axis
that is no-op in only some cells is a **warning** (partial no-op — the
family owner may drop it to stop wasting trial budget; the wave-2 grid
dropped ``srng`` on exactly that basis, card 7be928ff).

Families with no trial evidence are reported as ``unevaluated`` — the
absence of data never rejects an axis, it only means this check has
nothing to say yet.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from forex_bot.factory.hygiene_triage import detect_noop_axes

__all__ = [
    "AxisFinding",
    "axis_effectiveness_report",
    "load_trials_rows",
]


class AxisFinding(dict):
    """One rejected-or-warned axis: ``{"family", "axis", "disposition", "detail"}``."""


def _normalize_trial_row(row: dict[str, Any]) -> dict[str, Any]:
    """Map hygiene-output rows (flat metrics) onto trial-row shape.

    ``hygiene_triage.metric_key`` reads ``trial["aggregated"]``; the raw
    fan-out trial rows carry that nested dict, while the hygiene tool's
    own ``per_trial_rows.json`` output stores the same metrics flat.
    Normalize so ONE metric-vector definition sees both.
    """
    if "aggregated" in row:
        return row
    if not any(k in row for k in ("mean_sharpe", "mean_pf", "mean_win_rate")):
        return row
    return {
        **row,
        "aggregated": {
            "mean_sharpe": row.get("mean_sharpe"),
            "mean_pf": row.get("mean_pf"),
            "mean_win_rate": row.get("mean_win_rate"),
            "windows_passed": row.get("windows_passed"),
            "total_windows": row.get("total_windows"),
        },
    }


def load_trials_rows(path: Path) -> list[dict[str, Any]]:
    """Load per-trial rows from ``trials.jsonl`` (jsonl) or a JSON list.

    Both raw fan-out trial rows and hygiene ``per_trial_rows`` carry the
    fields the metric vector needs (``family``, ``timeframe``,
    ``params``, ``aggregated``, ``n_signals``).  Missing file → empty
    list (the caller then sees every family as ``unevaluated``).
    """
    path = Path(path)
    if not path.exists():
        return []
    text = path.read_text()
    if not text.strip():
        return []
    rows: list[dict[str, Any]] = []
    if path.suffix == ".jsonl":
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    else:
        data = json.loads(text)
        if isinstance(data, list):
            rows = data
        else:
            # Hygiene-style wrapper objects.
            for key in ("rows", "trials"):
                if isinstance(data.get(key), list):
                    rows = data[key]
                    break
    return [_normalize_trial_row(row) for row in rows]


def axis_effectiveness_report(
    trials: list[dict[str, Any]],
    declared_axes: dict[str, tuple[str, ...]],
    axis_aliases: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Evaluate every declared grid axis against per-trial evidence.

    ``declared_axes`` maps family id → tuple of axis names the grid
    intends to emit.  ``axis_aliases`` optionally maps family id →
    ``{row_key_alias: canonical_axis}`` — trial rows key params by the
    grid axis ABBREVIATIONS (hygiene rows carry ``params`` like
    ``{'dc': 20}``), so the emitter derives the alias map from
    ``FAMILY_GRIDS[..].axis_abbrevs`` and both key styles evaluate.
    Returns a report dict::

        {
          "rejected":   [AxisFinding, ...],   # no-op in EVERY varied cell
          "warnings":   [AxisFinding, ...],   # no-op in some cells
          "effective":  [AxisFinding, ...],   # alters the vector in >=1 cell
          "unevaluated": [AxisFinding, ...],  # no trial evidence for family
          "cells_evaluated": [(family, timeframe), ...],
        }

    Exit-convention for callers (the emitter CLI): ``rejected`` non-empty
    ⇒ definition-time rejection, fail loud, do not emit the grid.
    """
    aliases = axis_aliases or {}

    def _keys_for(family: str, axis: str) -> set[str]:
        """Row param keys that carry this axis (canonical + aliases)."""
        keys = {axis}
        keys |= {a for a, canonical in aliases.get(family, {}).items()
                 if canonical == axis}
        return keys

    noop_by_cell: dict[tuple[str, str], list[str]] = {}
    cells_with_trials: set[tuple[Any, Any]] = set()
    if trials:
        noop_by_cell = _noop_axes(trials)
        cells_with_trials = {(t.get("family"), t.get("timeframe")) for t in trials}

    axis_keys = {
        (family, axis): _keys_for(family, axis)
        for family, axes in declared_axes.items() for axis in axes
    }
    axis_cell_values: dict[tuple[Any, Any, Any], set[Any]] = defaultdict(set)
    for t in trials:
        family = t.get("family")
        tf = t.get("timeframe")
        for key, value in (t.get("params") or {}).items():
            for akey, keys in axis_keys.items():
                if akey[0] == family and key in keys:
                    axis_cell_values[(family, akey[1], tf)].add(value)

    rejected: list[AxisFinding] = []
    warnings: list[AxisFinding] = []
    effective: list[AxisFinding] = []
    unevaluated: list[AxisFinding] = []

    for family, axes in declared_axes.items():
        family_cells = sorted(c for c in cells_with_trials if c[0] == family)
        if not family_cells:
            for axis in axes:
                unevaluated.append(
                    AxisFinding(
                        family=family, axis=axis, disposition="unevaluated",
                        detail="no trial rows for this family",
                    )
                )
            continue
        for axis in axes:
            keys = axis_keys[(family, axis)]
            # Rin round-1 F2 (card 7be928ff): variation is measured PER CELL —
            # an axis pinned (single-valued) in one cell must not inherit
            # variation evidence from its other cells.
            varied_cells = sorted(
                cell for cell in family_cells
                if len(axis_cell_values.get((family, axis, cell[1]), ())) >= 2
            )
            if not varied_cells:
                unevaluated.append(
                    AxisFinding(
                        family=family, axis=axis, disposition="unevaluated",
                        detail="axis carries a single value in every cell "
                        "(no variation to test)",
                    )
                )
                continue
            noop_cells = [
                cell for cell in varied_cells
                if keys & set(noop_by_cell.get(cell, []))
            ]
            detail = f"no-op cells {noop_cells!r} of varied cells {varied_cells!r}"
            if len(noop_cells) == len(varied_cells):
                rejected.append(
                    AxisFinding(
                        family=family, axis=axis, disposition="rejected",
                        detail=f"no-op in every varied cell: {detail}",
                    )
                )
            elif noop_cells:
                warnings.append(
                    AxisFinding(
                        family=family, axis=axis, disposition="warning",
                        detail=f"partial no-op: {detail}",
                    )
                )
            else:
                effective.append(
                    AxisFinding(
                        family=family, axis=axis, disposition="effective",
                        detail=f"alters the metric vector in all of {varied_cells!r}",
                    )
                )

    return {
        "rejected": rejected,
        "warnings": warnings,
        "effective": effective,
        "unevaluated": unevaluated,
        "cells_evaluated": sorted(cells_with_trials),
    }


def _noop_axes(trials: list[dict[str, Any]]) -> dict[tuple[str, str], list[str]]:
    """``detect_noop_axes`` wrapper that builds its own cluster map."""
    from forex_bot.factory.hygiene_triage import cluster_trials

    clusters = cluster_trials(trials)
    return detect_noop_axes(trials, clusters)
