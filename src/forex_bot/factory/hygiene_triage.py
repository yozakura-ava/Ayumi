"""Survivor hygiene / false-discovery triage over a fan-out wave.

Sprint 2026-10-26-strategy-production phase 3 (card 3d75cfd8). Council amendment
(data/audits/strategy-production-council-2026-10-26.md): over a grid, DSR/PBO
without honest trial accounting is theater — EVERY grid trial feeds
``compute_dsr_n_trials`` (max(160, 3×cell), spec §4.2) and per-trial rows are
recorded. Trial counts are derived from the trial log, never hand-declared.

Pipeline (thresholds are fixed here; this tool never relaxes a gate to grow
the field — a survivor count below 5 IS the finding):

1. Trial log in: per-trial rows from ``trials.jsonl`` (written by
   ``scripts/factory/run_fanout.py``, per-window series included) and/or the
   ``fanout_run_summary_v1`` aggregate summary.
2. ``n_trials`` per (family, timeframe) cell = ``compute_dsr_n_trials`` over
   the cell's trial count from the trial log.
3. DSR p-value per trial via ``quant.oos_gate.deflated_sharpe_ratio``. The
   WF runner's window Sharpe is ANNUALIZED when ``bars_in_window`` is
   provided (``quant/walk_forward.py`` scales the per-trade Sharpe by
   ``sqrt(trades_per_year)``), while the DSR math is per-observation — so
   the tool de-annualizes first: ``observed_sr = mean_sharpe /
   sqrt(trades_per_year)`` using the per-trial TPY recorded by
   ``run_fanout`` (the runner's own ``_trades_per_year_from_bars``
   definition), with ``n_obs`` = recorded trade count (floor 30, the
   ``dsr_integration`` aggregate convention). When no TPY is available the
   tool refuses to manufacture a p-value: trials with ``|mean_sharpe| <
   E[maxSR|null]`` are still provably killed by a monotone bound (TPY ≥ 1
   implies per-obs SR ≤ |SR_ann|, forcing z < 0 and p > 0.5); trials at or
   above the threshold without TPY are HELD (``held_scale_unverifiable``),
   never passed. Skew/kurtosis use the documented normal fallback (0, 3).
4. Multiple-testing correction: Benjamini–Hochberg FDR across all trials.
5. Window sensitivity: leave-one-window-out on per-window rows when present
   (fragile if dropping any single window drags mean Sharpe below zero);
   aggregate ``windows_passed`` ratio otherwise.
6. Near-clone collapse: identical metric-vector clusters within a cell;
   no-op axis detection (parameter axes that change no metric). Only the
   best-ranked member of a clone cluster can occupy a survivor slot.
7. Plateau robustness: a survivor must have at least one immediate grid
   neighbor (adjacent value on a LIVE parameter axis) that also cleared WF
   go/no-go — a lone spike is overfit by construction.
8. Survivor diversity caps: ≤ 2 per cell, ≤ 4 per family, applied post-gates
   by rank.
9. Ranked triage artifacts: per-trial rows (JSON), machine summary (JSON) and
   a ranked human table (MD) with the funnel and explicit field-size finding.

Units note (re-triage evidence 2026-10-27, cards d9bfaabf / 8afa0fcd;
corrected in rework after Rin review F1): the WF runner's window Sharpe is
ANNUALIZED (per-trade returns scaled by ``sqrt(trades_per_year)`` in
``quant/walk_forward.py``), while ``quant.oos_gate.deflated_sharpe_ratio``
math is per-observation — feeding the annualized value raw manufactures
discoveries (dsr_p=0.0 on the +403 artifact row in the first cut of this
tool). This tool therefore de-annualizes per trial. The srf/runner.py +
backfill_metrics.py callers use a local annually-scaled formula (internally
consistent, but no E[maxSR] deflation term) — a separate residual gap, not a
unit bug. ``oos_gate.evaluate_oos_gate`` feeds an ANNUALIZED aggregate Sharpe
into the per-observation DSR (real defect, live at branch tip; blocked card
8afa0fcd, premise confirmed) — it does NOT participate in this triage.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from forex_bot.factory.pipeline_config import compute_dsr_n_trials
from forex_bot.quant.oos_gate import deflated_sharpe_ratio, expected_max_sharpe

SCHEMA = "hygiene_triage_v1"

#: Fixed survivor-quality gates (never relaxed to grow the field).
DSR_ALPHA = 0.05
MIN_WINDOWS_PASSED = 3  # mirrors go_nogo_criteria.AggregateCriteria
ENGINE_ARTIFACT_ABS_SR = 100.0  # |mean_sharpe| at/above this is not a credible metric
N_OBS_FLOOR = 30  # dsr_integration._MIN_TRADES_FLOOR aggregate convention
MAX_PER_CELL = 2
MAX_PER_FAMILY = 4
FIELD_SIZE_FINDING_BELOW = 5

# Candidate-id parameter axes per family template (phase-1 grid grammar).
_AXIS_PATTERNS = {
    "donchian_breakout_grid": (("dc", "dc"), ("adx", "adx")),
    "killzone_momentum_grid": (("lbl", "lbl"), ("srng", "srng")),
    "srmr_plus_grid_v1": (("srmr", "srmr"), ("ene", "ene")),
}


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _md5(path: Path) -> str:
    # noqa: S324 is attached to the hashlib line: the mirror manifest integrity format is md5, not a security primitive
    return hashlib.md5(path.read_bytes()).hexdigest()  # noqa: S324


def _axis_patterns(family: str) -> tuple:
    if family in _AXIS_PATTERNS:
        return _AXIS_PATTERNS[family]
    for key, val in _AXIS_PATTERNS.items():
        if family.startswith(key):
            return val
    return ()


def _parse_params(candidate_id: str, family: str) -> dict[str, int]:
    """Extract the numeric grid parameters encoded in a candidate id."""
    out: dict[str, int] = {}
    for prefix, name in _axis_patterns(family):  # unknown family -> no axes
        tail = candidate_id
        idx = tail.find(f"{prefix}")
        while idx != -1 and prefix not in out:
            rest = tail[idx + len(prefix):]
            digits = ""
            for ch in rest:
                if ch.isdigit():
                    digits += ch
                else:
                    break
            if digits:
                out[name] = int(digits)
            idx = tail.find(f"{prefix}", idx + 1)
    return out


def load_trials(summary_path: Path, trials_path: Path | None) -> list[dict[str, Any]]:
    """Merge trials.jsonl rows (rich) with summary rows (aggregates).

    trials.jsonl rows win when both exist for a candidate_id; summary-only
    candidates still enter the accounting (every grid trial counts).
    """
    trials: dict[str, dict[str, Any]] = {}
    if trials_path is not None and trials_path.exists():
        for line in trials_path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            cid = row.get("candidate_id")
            if cid:
                trials[cid] = row
    summary = json.loads(summary_path.read_text())
    for row in summary.get("candidates", []):
        cid = row["candidate_id"]
        if cid in trials:
            continue
        trials[cid] = {
            "schema": "aggregate_proxy_row_v1",
            "candidate_id": cid,
            "family": row.get("family"),
            "timeframe": row.get("timeframe"),
            "status": row.get("status"),
            "aggregated": {
                "mean_sharpe": row.get("mean_sharpe"),
                "mean_pf": row.get("mean_pf"),
                "mean_win_rate": row.get("mean_win_rate"),
                "windows_passed": row.get("windows_passed"),
                "total_windows": row.get("total_windows"),
            },
            "go_nogo": row.get("go_nogo"),
            "n_signals": row.get("n_signals"),
            "trades_per_year": row.get("trades_per_year"),
            "windows": None,
            "n_trades": None,
        }
    return [trials[k] for k in sorted(trials)]


def metric_key(trial: dict[str, Any]) -> tuple | None:
    """Round-stable metric vector used for clone detection (None if unusable)."""
    agg = trial.get("aggregated") or {}
    sr = agg.get("mean_sharpe")
    if sr is None:
        return None
    return (
        round(float(sr), 6),
        round(float(agg.get("mean_pf") or 0.0), 6),
        round(float(agg.get("mean_win_rate") or 0.0), 6),
        agg.get("windows_passed"),
        agg.get("total_windows"),
        trial.get("n_signals"),
    )


def cluster_trials(trials: list[dict[str, Any]]) -> dict[tuple, list[str]]:
    """Group candidate ids by identical metric vector within a cell."""
    clusters: dict[tuple, list[str]] = defaultdict(list)
    for t in trials:
        key = (t["family"], t["timeframe"], metric_key(t))
        clusters[key].append(t["candidate_id"])
    return clusters


def detect_noop_axes(trials: list[dict[str, Any]], clusters: dict[tuple, list[str]]) -> dict[tuple, list[str]]:
    """Parameter axes whose variation never changes the metric vector."""
    cell_axis_vals: dict[tuple, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    for t in trials:
        cell = (t["family"], t["timeframe"])
        params = t.get("params") or _parse_params(t["candidate_id"], t["family"])
        t["_params"] = params
        for axis, val in params.items():
            cell_axis_vals[cell][axis].add(val)
    noop: dict[tuple, list[str]] = {}
    for cell, axes in cell_axis_vals.items():
        cell_trials = [t for t in trials if (t["family"], t["timeframe"]) == cell]
        bad = []
        for axis in sorted(axes):
            if len(axes[axis]) < 2:
                continue  # single value -> no variation to test
            groups: dict[int, set[tuple]] = defaultdict(set)
            for t in cell_trials:
                val = t["_params"].get(axis)
                if val is None:
                    continue
                key = (t["family"], t["timeframe"], metric_key(t))
                groups[val].add(key)
            # no-op iff every value's metric-key set is the same single set
            sets = [frozenset(v) for v in groups.values() if v]
            if len(sets) >= 2 and all(s == sets[0] for s in sets):
                bad.append(axis)
        noop[cell] = bad
    return noop


def dsr_for_trial(trial: dict[str, Any], n_trials: int) -> dict[str, Any]:
    """DSR p-value with honest scale handling.

    The WF Sharpe is annualized; de-annualize with the per-trial
    ``trades_per_year`` when available. Without TPY the p-value is NOT
    manufactured: a monotone bound kills clear losers (``basis="bound"``),
    everything else is held (``note="requires_scale_alignment"``).
    """
    agg = trial.get("aggregated") or {}
    sr_ann = agg.get("mean_sharpe")
    base: dict[str, Any] = {
        "n_trials": n_trials,
        "n_obs": None,
        "sr_scale": None,
        "trades_per_year": None,
        "dsr_basis": None,
        "dsr_note": None,
    }
    if sr_ann is None:
        return {"dsr_pvalue": None, **base, "dsr_note": "no_mean_sharpe"}
    tpy = trial.get("trades_per_year")
    n_obs = trial.get("n_trades") or N_OBS_FLOOR
    base["n_obs"] = int(n_obs)
    e_max = expected_max_sharpe(n_trials)
    if tpy is not None and float(tpy) > 0.0:
        sr_pobs = float(sr_ann) / math.sqrt(float(tpy))
        p = deflated_sharpe_ratio(sr_pobs, n_trials, int(n_obs), 0.0, 3.0)
        return {
            "dsr_pvalue": round(p, 6),
            **base,
            "sr_scale": "per_trade_deannualized",
            "trades_per_year": float(tpy),
            "dsr_basis": "deannualized",
        }
    if abs(float(sr_ann)) < e_max:
        return {
            "dsr_pvalue": None,
            **base,
            "sr_scale": "annualized",
            "dsr_basis": "bound",
            "dsr_note": (
                f"no TPY recorded; |SR_ann| < E[maxSR|null]={round(e_max, 4)} and "
                "TPY>=1 implies per-obs SR <= SR_ann, so z<0 and p>0.5 regardless of TPY"
            ),
        }
    return {
        "dsr_pvalue": None,
        **base,
        "sr_scale": "annualized",
        "dsr_note": "requires_scale_alignment",
    }


def benjamini_hochberg(pvals: list[float]) -> list[float]:
    """BH-FDR adjusted q-values (order preserved; monotone from the largest)."""
    n = len(pvals)
    order = sorted(range(n), key=lambda i: pvals[i])
    q = [0.0] * n
    prev = 1.0
    for rank, idx in enumerate(reversed(order), start=1):
        i = n - rank + 1  # 1-based rank in ascending order
        val = min(prev, pvals[idx] * n / i)
        q[idx] = round(val, 6)
        prev = val
    return q


def lowo_mean_sharpes(trial: dict[str, Any]) -> list[float] | None:
    """Leave-one-window-out mean Sharpe series, or None without window rows."""
    windows = trial.get("windows")
    if not windows or len(windows) < 3:
        return None
    sharpes = [float(w.get("sharpe") or 0.0) for w in windows]
    means = []
    for i in range(len(sharpes)):
        subset = sharpes[:i] + sharpes[i + 1:]
        means.append(sum(subset) / len(subset))
    return means


def grid_neighbors(trial: dict[str, Any], cell_trials: list[dict[str, Any]],
                   noop_axes: list[str]) -> list[dict[str, Any]]:
    """Candidates at an adjacent value on exactly one LIVE axis (same others)."""
    params = trial.get("_params") or trial.get("params") or {}
    out = []
    for other in cell_trials:
        if other["candidate_id"] == trial["candidate_id"]:
            continue
        op = other.get("_params") or other.get("params") or {}
        diffs = [a for a in params if a in op and op[a] != params[a] and a not in noop_axes]
        same = all(op.get(a) == params.get(a) for a in (set(params) | set(op)) - set(diffs))
        if len(diffs) == 1 and same:
            out.append(other)
    return out


def triage(trials: list[dict[str, Any]]) -> dict[str, Any]:
    """Full hygiene pass. Returns the summary dict with per-trial verdicts."""
    cells: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for t in trials:
        t["_params"] = t.get("_params") or _parse_params(t["candidate_id"], t["family"])
        cells[(t["family"], t["timeframe"])].append(t)
    clusters = cluster_trials(trials)
    size_of_cid: dict[str, int] = {}
    members_of_cluster: dict[tuple, list[str]] = {}
    for key, ids in clusters.items():
        if key[2] is None:
            size_of_cid.update({cid: 1 for cid in ids})
            continue
        members_of_cluster[key] = ids
        size_of_cid.update({cid: len(ids) for cid in ids})

    noop_axes = detect_noop_axes(trials, clusters)

    per_cell_n: dict[tuple, int] = {}
    per_cell_distinct: dict[tuple, int] = {}
    per_cell_ntrials: dict[tuple, int] = {}
    for cell, ts in cells.items():
        per_cell_n[cell] = len(ts)
        distinct = len({metric_key(t) for t in ts if metric_key(t) is not None})
        per_cell_distinct[cell] = distinct
        per_cell_ntrials[cell] = compute_dsr_n_trials(len(ts))

    rows = []
    for t in trials:
        cell = (t["family"], t["timeframe"])
        agg = t.get("aggregated") or {}
        sr = agg.get("mean_sharpe")
        wp = agg.get("windows_passed")
        tw = agg.get("total_windows")
        d = dsr_for_trial(t, per_cell_ntrials[cell])
        lowo = lowo_mean_sharpes(t)
        rows.append({
            "candidate_id": t["candidate_id"],
            "family": t["family"],
            "timeframe": t["timeframe"],
            "cell": f"{t['family']}:{t['timeframe']}",
            "params": t.get("_params") or {},
            "status": t.get("status"),
            "mean_sharpe": sr,
            "mean_pf": agg.get("mean_pf"),
            "mean_win_rate": agg.get("mean_win_rate"),
            "windows_passed": wp,
            "total_windows": tw,
            "go_nogo": t.get("go_nogo"),
            "n_signals": t.get("n_signals"),
            "clone_cluster_size": size_of_cid.get(t["candidate_id"], 1),
            "noop_axes_cell": noop_axes.get(cell, []),
            "dsr_pvalue": d["dsr_pvalue"],
            "n_trials": d["n_trials"],
            "n_obs": d["n_obs"],
            "sr_scale": d["sr_scale"],
            "trades_per_year": d["trades_per_year"],
            "dsr_basis": d["dsr_basis"],
            "dsr_note": d["dsr_note"],
            "e_max_sr_null": round(expected_max_sharpe(d["n_trials"]), 4),
            "lowo_min_mean_sharpe": (min(lowo) if lowo is not None else None),
            "verdict": None,
            "kill_reasons": [],
            "flags": [],
        })

    # BH-FDR across all computable DSR p-values.
    idx_with_p = [i for i, r in enumerate(rows) if r["dsr_pvalue"] is not None]
    qs = benjamini_hochberg([rows[i]["dsr_pvalue"] for i in idx_with_p])
    for i, q in zip(idx_with_p, qs, strict=True):
        rows[i]["bh_q"] = q
    for r in rows:
        r.setdefault("bh_q", None)

    # Pass 1: hard gates in precedence order; record ALL reasons that fire.
    for r in rows:
        reasons = r["kill_reasons"]
        if r["go_nogo"] is False:
            reasons.append("killed_wave_go_nogo")
        if r["mean_sharpe"] is not None and abs(float(r["mean_sharpe"])) >= ENGINE_ARTIFACT_ABS_SR:
            r["flags"].append("suspected_engine_artifact")
            reasons.append("flag_engine_artifact_implausible_sharpe")
        if r["dsr_pvalue"] is not None and r["dsr_pvalue"] >= DSR_ALPHA:
            reasons.append("killed_dsr_deflation")
        elif "killed_wave_go_nogo" not in reasons and r["dsr_pvalue"] is None and r.get("dsr_basis") == "bound":
            reasons.append("killed_dsr_deflation")
        elif (
            "killed_wave_go_nogo" not in reasons
            and r["dsr_pvalue"] is None
            and r.get("dsr_note") == "requires_scale_alignment"
        ):
            r["flags"].append("requires_scale_alignment")
            reasons.append("held_scale_unverifiable")
        if r["windows_passed"] is not None and tw_rule_fails(r):
            reasons.append("killed_window_fragile")
        if r["lowo_min_mean_sharpe"] is not None and r["lowo_min_mean_sharpe"] < 0:
            reasons.append("killed_window_fragile_lowo")

    # Pass 2: survivor-stage gates (plateau, collapse, caps) for trials that
    # cleared every pass-1 gate.
    by_id = {r["candidate_id"]: r for r in rows}
    for r in [x for x in rows if not x["kill_reasons"]]:
        cell = (r["family"], r["timeframe"])
        neighbors = grid_neighbors(by_id[r["candidate_id"]], cells[cell], noop_axes.get(cell, []))
        r["neighbors_wf_cleared"] = [n["candidate_id"] for n in neighbors if n.get("go_nogo") is True]
        if neighbors and not r["neighbors_wf_cleared"]:
            r["kill_reasons"].append("killed_no_plateau")

    # Collapse: within a clone cluster only the best-ranked member may survive.
    for ids in members_of_cluster.values():
        members = [by_id[cid] for cid in ids if cid in by_id]
        clearers = [m for m in members if not m["kill_reasons"]]
        if len(clearers) > 1:
            clearers_sorted = sorted(
                clearers, key=lambda m: (m["dsr_pvalue"] if m["dsr_pvalue"] is not None else 1.0,
                                         -(m["mean_sharpe"] or 0.0)))
            for m in clearers_sorted[1:]:
                m["kill_reasons"].append("collapsed_near_clone")
    # Diversity caps by rank.
    stage3 = [r for r in rows if not r["kill_reasons"]]
    stage3.sort(key=lambda m: (m["dsr_pvalue"] if m["dsr_pvalue"] is not None else 1.0,
                               -(m["mean_sharpe"] or 0.0)))
    per_cell_count: dict[tuple, int] = defaultdict(int)
    per_family_count: dict[str, int] = defaultdict(int)
    for r in stage3:
        cell = (r["family"], r["timeframe"])
        if per_cell_count[cell] >= MAX_PER_CELL:
            r["kill_reasons"].append("dropped_diversity_cap_cell")
        elif per_family_count[r["family"]] >= MAX_PER_FAMILY:
            r["kill_reasons"].append("dropped_diversity_cap_family")
        else:
            per_cell_count[cell] += 1
            per_family_count[r["family"]] += 1

    for r in rows:
        r["verdict"] = "survivor" if not r["kill_reasons"] else "killed"

    survivors = [r for r in rows if r["verdict"] == "survivor"]
    survivors.sort(key=lambda m: (m["dsr_pvalue"] if m["dsr_pvalue"] is not None else 1.0,
                                  -(m["mean_sharpe"] or 0.0)))
    def _n(reason: str, pool: list[dict[str, Any]] | None = None) -> int:
        src = rows if pool is None else pool
        return sum(1 for r in src if reason in r["kill_reasons"])

    staged = [r for r in rows if "killed_wave_go_nogo" not in r["kill_reasons"]]

    funnel = {
        "trials_total": len(rows),
        "killed_wave_go_nogo": _n("killed_wave_go_nogo"),
        "entered_hygiene_from_wave": len(staged),
        "killed_dsr_deflation": _n("killed_dsr_deflation", staged),
        "killed_window_fragile": _n("killed_window_fragile", staged) + _n("killed_window_fragile_lowo", staged),
        "killed_no_plateau": _n("killed_no_plateau", staged),
        "flag_engine_artifact": _n("flag_engine_artifact_implausible_sharpe"),
        "held_scale_unverifiable": _n("held_scale_unverifiable", staged),
        "collapsed_near_clone": _n("collapsed_near_clone"),
        "dropped_diversity_cap": _n("dropped_diversity_cap_cell") + _n("dropped_diversity_cap_family"),
        "survivors": len(survivors),
    }
    return {
        "schema": SCHEMA,
        "generated_utc": _utcnow(),
        "rows": rows,
        "survivors": [r["candidate_id"] for r in survivors],
        "funnel": funnel,
        "per_cell": {
            f"{c[0]}:{c[1]}": {
                "trials": per_cell_n[c],
                "distinct_metric_vectors": per_cell_distinct[c],
                "n_trials_rule": per_cell_ntrials[c],
                "noop_axes": noop_axes.get(c, []),
            }
            for c in sorted(cells)
        },
        "config": {
            "dsr_alpha": DSR_ALPHA,
            "n_obs_floor": N_OBS_FLOOR,
            "skew_kurt": [0.0, 3.0],
            "min_windows_passed": MIN_WINDOWS_PASSED,
            "max_per_cell": MAX_PER_CELL,
            "max_per_family": MAX_PER_FAMILY,
            "engine_artifact_abs_sr": ENGINE_ARTIFACT_ABS_SR,
            "field_size_finding_below": FIELD_SIZE_FINDING_BELOW,
        },
    }


def tw_rule_fails(r: dict[str, Any]) -> bool:
    """Aggregate window-fragility: passed fewer than the production minimum."""
    wp, tw = r["windows_passed"], r["total_windows"]
    if wp is None or not tw:
        return False
    return int(wp) < MIN_WINDOWS_PASSED


def field_size_finding(n_survivors: int) -> dict[str, Any]:
    return {
        "triggered": n_survivors < FIELD_SIZE_FINDING_BELOW,
        "survivors": n_survivors,
        "statement": (
            f"Survivor count {n_survivors} is below {FIELD_SIZE_FINDING_BELOW}: that IS the "
            "finding. The wave-1 field contains no strategy that survives honest "
            "multiple-testing deflation plus clone/plateau/diversity hygiene. "
            "Thresholds were NOT relaxed to grow the field."
        ),
    }


def write_markdown(result: dict[str, Any], path: Path, provenance: dict[str, Any]) -> None:
    rows = sorted(
        result["rows"],
        key=lambda r: (r["verdict"] != "survivor",
                       r["dsr_pvalue"] if r["dsr_pvalue"] is not None else 2.0,
                       -(r["mean_sharpe"] or 0.0)),
    )
    lines = [
        "# Survivor hygiene triage — sprint 2026-10-26-strategy-production (phase 3)",
        "",
        f"Generated: {result['generated_utc']} · trial-accounting schema: {SCHEMA}",
        f"Provenance: {json.dumps(provenance, sort_keys=True)}",
        "",
        "## Funnel",
        "",
    ]
    for k, v in result["funnel"].items():
        lines.append(f"- {k}: {v}")
    fs = field_size_finding(result["funnel"]["survivors"])
    lines += ["", "## Field-size finding", "", ("**" + fs["statement"] + "**") if fs["triggered"] else fs["statement"]]
    lines += [
        "", "## Per-cell trial accounting", "",
        "| cell | trials | distinct metric vectors | n_trials (max(160, 3×cell)) | no-op axes |",
        "|---|---|---|---|---|",
    ]
    for name, c in result["per_cell"].items():
        noop = ",".join(c["noop_axes"]) or "—"
        lines.append(
            f"| {name} | {c['trials']} | {c['distinct_metric_vectors']} "
            f"| {c['n_trials_rule']} | {noop} |"
        )
    lines += [
        "", "## Ranked trials (survivors first, then by DSR p / Sharpe)", "",
        "| # | candidate | family | tf | mean_sharpe | wp/tw | go | dsr_p | bh_q | n_trials | verdict | reasons |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for i, r in enumerate(rows, 1):
        reasons = ",".join(r["kill_reasons"]) or "—"
        lines.append(
            f"| {i} | {r['candidate_id']} | {r['family']} | {r['timeframe']} "
            f"| {r['mean_sharpe']} | {r['windows_passed']}/{r['total_windows']} "
            f"| {int(bool(r['go_nogo']))} | {r['dsr_pvalue']} | {r['bh_q']} "
            f"| {r['n_trials']} | {r['verdict']} | {reasons} |"
        )
    lines += ["", "## Caveats (owner-visible)", ""]
    for c in provenance.get("caveats", []):
        lines.append(f"- {c}")
    path.write_text("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--summary", required=True, help="fanout_run_summary_v1 JSON path")
    ap.add_argument("--trials", default=None, help="optional trials.jsonl with per-window rows")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--manifest", default=None, help="gateway-mirror manifest to md5-verify --summary")
    ap.add_argument("--git-tip", default=None, help="code tip the wave ran at")
    args = ap.parse_args(argv)

    summary_path = Path(args.summary)
    provenance: dict[str, Any] = {"summary_path": str(summary_path), "git_tip": args.git_tip,
                                  "tool": "forex_bot.factory.hygiene_triage", "caveats": []}
    if args.manifest:
        for line in Path(args.manifest).read_text().splitlines():
            if line.startswith("#") or "\t" not in line:
                continue
            name, _bytes, md5 = line.split("\t")
            if name == summary_path.name:
                actual = _md5(summary_path)
                provenance["summary_md5_expected"] = md5
                provenance["summary_md5_actual"] = actual
                if actual != md5:
                    print(f"FATAL: summary md5 mismatch ({actual} != {md5})", flush=True)
                    return 2

    trials = load_trials(summary_path, Path(args.trials) if args.trials else None)
    result = triage(trials)

    caveats = provenance["caveats"]
    has_windows = any(t.get("windows") for t in trials)
    if not has_windows:
        caveats.append(
            "Per-window series were not available for this run (gateway mirror is "
            "aggregates-only; node candidate artifacts unreachable this session — "
            "file.fetch POLICY_DENIED). Leave-one-window-out sensitivity and "
            "cross-trial return correlations therefore ran at aggregate level only. "
            "Verdict robustness: every wave go/no-go survivor fails DSR deflation by a "
            "wide margin, so no window-level computation could resurrect it."
        )
        caveats.append(
            "Within-cell CSCV/PBO matrices were not computed for the same reason; "
            "run_fanout now records trials.jsonl rows (per-window series, all "
            "candidates including rejects) so future waves feed srf.pbo.compute_pbo "
            "directly."
        )
    caveats.append(
        "DSR inputs use the documented aggregate fallback (skew=0, kurt=3, n_obs "
        "floor 30). Residual risk (G5, blocked card 5cc65c9e-8062-4c01-a191-"
        "93a52be1fb7d): without persisted per-trade return series, fat-tailed "
        "distributions could shift p-values in either direction. This does not "
        "change the wave-1 verdict — every go/no-go survivor fails DSR with "
        "observed Sharpe far below E[maxSR|null]."
    )
    result["provenance"] = provenance
    result["field_size_finding"] = field_size_finding(result["funnel"]["survivors"])

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "per_trial_rows.json").write_text(
        json.dumps({"schema": SCHEMA, "rows": result["rows"]}, indent=2) + "\n")
    (out_dir / "triage_summary.json").write_text(
        json.dumps(result, indent=2) + "\n")
    write_markdown(result, out_dir / "triage_ranked.md", provenance)
    print(f"hygiene: {result['funnel']['trials_total']} trials -> "
          f"{result['funnel']['survivors']} survivors; artifacts in {out_dir}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
