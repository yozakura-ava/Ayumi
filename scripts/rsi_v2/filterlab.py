"""B3 filter lab: composable remove-only predicates + greedy selection (RSI2-7).

DISCOVERY PARTITION ONLY (RSI2-14): greedy forward selection ranks candidate
remove-only stacks on the hypothesis's registered discovery partition — never
on evaluation data. Conversion reads evaluation rows in ``rsi_v2.conversion``
(a separate module; the two share no row-fetching code path and conversion
never imports this module — stacks cross the firewall as plain data).

Design of record: docs/designs/rsi2-b3/rsi2-b3-implementation-design.md §4
(predicates, composition, greedy), §5 (selection-side partition discipline),
§8 (``ayumi-filter-stack-v1`` record). All 10 design ambiguities were ruled
on card 41ca0648 (Q4 ops ``{==, !=}``; Q5 objective = max expectancy_delta
with n_kept-desc / stack_id-asc tie-breaks and plateau stop; Q10 depth =
predicate count ≤ 3, survivor stacks remove the complement).

Load-bearing rules implemented here:

* **Remove-only is structural** (spec §9 L141): every evaluation asserts
  ``kept ⊆ before`` and ``|kept| == |before| − |removed|``; a predicate type
  that could add rows raises ``CompositionError`` — never silently widens.
* **Every intermediate stack is emitted** ("every intermediate logged"): each
  candidate evaluated at each greedy step wins its own
  ``ayumi-filter-stack-v1`` record with its own population + metrics —
  winners AND losers.
* **Contract-strict reads** (RSI2-4/16): axes are consulted against the
  header's per-cohort exclusion report BEFORE candidate enumeration; an axis
  excluded for any contributing cell contributes no predicates (the
  conservative pooled inheritance, shared with mining via
  ``mining.pooled_admissible_axes``).
* **Selection-side partition discipline**: a selection row qualifies only if
  its cell is one of the referenced registry records' cells AND its entry_ts
  lies within that cell's recorded span; anything else is
  ``SelectionPartitionError`` → per-cell HALT → cycle block (§8 L136).
  The lab never extends its own playground.
* **Determinism** (NFR-1): sorted iteration everywhere, no wall clock in
  stack records — the emitted stack set is a pure function of (TFT bytes,
  registry, hypothesis, run_id, code_commit).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from rsi_v2 import artifacts as A
from rsi_v2 import partitions as P
from rsi_v2.mining import AXIS_VALUE_FIELD, pooled_admissible_axes, value_groups

STACK_SCHEMA = "ayumi-filter-stack-v1"
#: Q10 ruling: depth = predicate count, hard cap 3 (spec RSI2-7).
MAX_DEPTH = 3
#: Selection-side floor (Q5 ruling): a candidate keeping fewer than this many
#: discovery trades is recorded (``below-selection-minimum``) but can never
#: win — greedy cannot chase vanishing populations. Inherited from the B2
#: ``MiningConfig.split_min_trades`` constant (the evaluation-side gate is C4).
SELECTION_MIN_KEPT = 30
#: inert = removes nothing or moves expectancy by less than this (§4).
INERT_EPSILON = 1e-12
#: Q4 ruling: both operators are remove-only (``!=`` removes all-but-value).
PREDICATE_OPS = ("==", "!=")
_GREEDY_TIE_BREAK = "n_kept desc, stack_id asc"


class CompositionError(RuntimeError):
    """The remove-only invariant was violated (§9 L141 unit item)."""


class SelectionPartitionError(RuntimeError):
    """A selection row fell outside the registered discovery spans (§5)."""


# ---------------------------------------------------------------------------
# predicates + stacks (plain data; canonical sorted serialization)
# ---------------------------------------------------------------------------
def validate_predicate(pred: dict[str, Any]) -> None:
    """A predicate is (feature_axis, op, value) over the 11-axis vocabulary."""
    for field in ("feature", "op", "value"):
        if field not in pred:
            raise CompositionError(f"predicate missing {field!r}: {pred!r}")
    if pred["feature"] not in AXIS_VALUE_FIELD:
        raise CompositionError(
            f"predicate feature {pred['feature']!r} is not one of the 11 "
            f"PROVENANCE_KEYS axes {sorted(AXIS_VALUE_FIELD)}")
    if pred["op"] not in PREDICATE_OPS:
        raise CompositionError(
            f"predicate op {pred['op']!r} not in {list(PREDICATE_OPS)} (Q4: "
            "both operators are remove-only)")


def canonical_predicates(predicates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sorted canonical predicate list (the stack's identity basis, Q4)."""
    return sorted(
        ({"feature": p["feature"], "op": p["op"], "value": p["value"]}
         for p in predicates),
        key=lambda p: json.dumps(p, sort_keys=True))


def stack_id(predicates: list[dict[str, Any]], hypothesis_id: str,
             run_id: str) -> str:
    """sha256[:16] of the sorted predicates + hypothesis + run (§8 schema)."""
    body = json.dumps(
        {"predicates": canonical_predicates(predicates),
         "hypothesis_id": hypothesis_id, "run_id": run_id},
        sort_keys=True).encode("utf-8")
    return hashlib.sha256(body).hexdigest()[:16]


def predicate_matches(row: dict[str, Any], pred: dict[str, Any]) -> bool:
    """Does ONE predicate match ONE row (value read via the mined axis map)?"""
    value = row["features"].get(AXIS_VALUE_FIELD[pred["feature"]])
    return value == pred["value"] if pred["op"] == "==" else value != pred["value"]


def stack_matches(row: dict[str, Any], predicates: list[dict[str, Any]]) -> bool:
    """Conjunction of the stack's predicates on one row."""
    return all(predicate_matches(row, p) for p in predicates)


def _assert_remove_only(before: list[dict[str, Any]], kept: list[dict[str, Any]],
                        removed: list[dict[str, Any]]) -> None:
    """§9 L141: kept = before − removed, asserted on EVERY evaluation."""
    kept_ids = [r["trade_id"] for r in kept]
    removed_ids = {r["trade_id"] for r in removed}
    before_ids = {r["trade_id"] for r in before}
    if len(set(kept_ids)) != len(kept_ids):
        raise CompositionError("kept population carries duplicate trade ids")
    if set(kept_ids) & removed_ids:
        raise CompositionError(
            f"{len(set(kept_ids) & removed_ids)} trade(s) are both kept and "
            "removed — the remove-only invariant is violated")
    unknown = set(kept_ids) - before_ids
    if unknown:
        raise CompositionError(
            f"{len(unknown)} kept trade(s) were not in the before population "
            f"(e.g. {sorted(unknown)[:3]}) — a predicate ADDED rows, which is "
            "structurally impossible for remove-only composition")
    if len(kept) + len(removed) != len(before):
        raise CompositionError(
            f"|kept| + |removed| = {len(kept) + len(removed)} != |before| "
            f"= {len(before)} — the partition of the before population is broken")


def apply_stack(before: list[dict[str, Any]], predicates: list[dict[str, Any]],
                direction: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Remove-only composition over ``before``; returns (kept, removed).

    direction=loser: remove rows matching the predicate conjunction (the
    registered anomaly's losers). direction=survivor (Q10): remove the
    COMPLEMENT — keep only the matching rows. Both directions only ever
    remove; the invariant is asserted, not assumed.
    """
    for p in predicates:
        validate_predicate(p)
    if direction not in ("loser", "survivor"):
        raise CompositionError(
            f"direction {direction!r} not in ('loser', 'survivor') (Q10)")
    matched = [r for r in before if stack_matches(r, predicates)]
    if direction == "loser":
        removed, kept = matched, [r for r in before if not stack_matches(r, predicates)]
    else:
        kept, removed = matched, [r for r in before if not stack_matches(r, predicates)]
    _assert_remove_only(before, kept, removed)
    return kept, removed


# ---------------------------------------------------------------------------
# discovery population (selection-side partition discipline, §5)
# ---------------------------------------------------------------------------
def resolve_discovery_records(registry: dict[str, Any],
                              span_refs: list[str]) -> list[dict[str, Any]]:
    """Resolve the hypothesis's discovery span_refs to registry records.

    Unresolved refs are a lock-time refusal upstream (eligibility); at
    selection time they are a loud ``SelectionPartitionError`` — the lab
    never mines an unregistered playground.
    """
    by_cohort = {rec["cohort"]: rec for rec in registry.get("records", [])}
    out = []
    for ref in span_refs:
        rec = by_cohort.get(ref)
        if rec is None:
            raise SelectionPartitionError(
                f"discovery span_ref {ref!r} does not resolve to a partition "
                "registry record — selection refuses (the lab never extends "
                "its own playground)")
        out.append(rec)
    return out


def discovery_population(rows: list[dict[str, Any]], registry: dict[str, Any],
                         span_refs: list[str]) -> list[dict[str, Any]]:
    """Rows inside the REGISTERED discovery spans, per-cell span-checked (§5).

    A selection row qualifies only if its cell is one of the referenced
    records' cells AND its entry_ts lies within that cell's recorded span
    (inclusive). Rows of unrelated cells are not this hypothesis's discovery
    population (skipped); a row IN a referenced cell outside the recorded
    span is a partition violation (``SelectionPartitionError`` → HALT).
    """
    records = resolve_discovery_records(registry, span_refs)
    cell_spans: dict[str, tuple[Any, Any]] = {}
    for rec in records:
        for cell_rec in rec.get("cells", []):
            cell_spans[cell_rec["cell"]] = (
                P.parse_ts(cell_rec["span"][0]), P.parse_ts(cell_rec["span"][1]))
    population: list[dict[str, Any]] = []
    for row in rows:
        span = cell_spans.get(row["cell_id"])
        if span is None:
            continue  # another cohort's rows — not this hypothesis's discovery
        entry = P.parse_ts(row["entry_ts"])
        if not (span[0] <= entry <= span[1]):
            raise SelectionPartitionError(
                f"selection row {row['trade_id']!r} (cell {row['cell_id']!r}, "
                f"entry {row['entry_ts']}) lies outside the registered "
                f"discovery span [{span[0].isoformat()} .. {span[1].isoformat()}] "
                "— SelectionPartitionError → per-cell HALT (RSI2-14; the lab "
                "never extends its own playground)")
        population.append(row)
    return population


def cell_boundary_fn(registry_records: list[dict[str, Any]]):
    """Per-cell H1/H2 boundary (registry cell record else cohort boundary)."""
    cell_b: dict[str, Any] = {}
    cohort_b: dict[str, Any] = {}
    for rec in registry_records:
        cohort_b[rec["cohort"]] = P.parse_ts(rec["boundary_ts"])
        for cell_rec in rec.get("cells", []):
            cell_b[cell_rec["cell"]] = P.parse_ts(cell_rec["boundary_ts"])

    def boundary(row: dict[str, Any]):
        return cell_b.get(row["cell_id"]) or cohort_b.get(
            row["cell_id"].split("@")[0])

    return boundary


# ---------------------------------------------------------------------------
# candidate universe (RSI2-16 consultation BEFORE enumeration)
# ---------------------------------------------------------------------------
def candidate_universe(rows: list[dict[str, Any]], header: dict[str, Any],
                       forced_predicates: list[dict[str, Any]],
                       ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Enumerate (axis, op, value) candidates from OBSERVED values on
    admissible axes; forced (registered-anomaly) candidates always enter the
    universe, and the RSI2-16 exclusion report drops excluded-axis candidates
    loudly via the admissibility report (design §4 / failure mode 11).
    """
    cells = sorted({r["cell_id"] for r in rows})
    admissible = pooled_admissible_axes(header, cells, tuple(AXIS_VALUE_FIELD))
    excluded_axes = sorted(set(AXIS_VALUE_FIELD) - set(admissible))

    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(pred: dict[str, Any], forced: bool) -> None:
        key = json.dumps({"feature": pred["feature"], "op": pred["op"],
                          "value": pred["value"]}, sort_keys=True)
        if key in seen:
            if forced:  # the registered anomaly may coincide with an enumerated
                for c in candidates:   # candidate — keep the forced marking
                    if json.dumps({"feature": c["feature"], "op": c["op"],
                                   "value": c["value"]}, sort_keys=True) == key:
                        c["forced"] = True
            return
        if pred["feature"] in excluded_axes:
            return  # recorded by the caller-level report below
        seen.add(key)
        candidates.append({"feature": pred["feature"], "op": pred["op"],
                           "value": pred["value"], "forced": forced})

    for axis in sorted(admissible):
        values = sorted(value_groups(rows, axis),
                        key=lambda v: json.dumps(v, sort_keys=True))
        for value in values:
            for op in PREDICATE_OPS:
                add({"feature": axis, "op": op, "value": value}, forced=False)

    dropped_forced: list[dict[str, Any]] = []
    for pred in canonical_predicates(forced_predicates):
        if pred["feature"] in excluded_axes:
            dropped_forced.append({**pred,
                                   "reason": ("axis excluded for this cohort "
                                              "(RSI2-16 <80% coverage)")})
            continue
        add({**pred}, forced=True)

    admissibility = {
        "excluded_axes": excluded_axes,
        "candidate_axes_available": sorted(admissible),
        "contributing_cells": cells,
        "forced_candidates": len(canonical_predicates(forced_predicates)),
        "forced_dropped_for_coverage": dropped_forced,
    }
    return candidates, admissibility


# ---------------------------------------------------------------------------
# stack metrics (discovery partition only)
# ---------------------------------------------------------------------------
def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else float("nan")


def h1_h2_flag(kept: list[dict[str, Any]], boundary_fn) -> str:
    """Mining-consistent halves flag of the kept population (disclosed,
    never gated — Q2-ruling posture): insufficient-halves when either half
    is below the selection minimum; else stable iff both halves agree in sign.
    ``boundary_fn`` maps a row to its H1/H2 boundary datetime (cohort or
    per-cell); rows without a boundary land in insufficient-halves.
    """
    h1, h2 = [], []
    for r in kept:
        b = boundary_fn(r)
        if b is None:
            return "insufficient-halves"
        (h1 if P.assign_half(r["entry_ts"], b) == "H1" else h2).append(r)
    if len(h1) < SELECTION_MIN_KEPT or len(h2) < SELECTION_MIN_KEPT:
        return "insufficient-halves"
    s1 = _mean([r["outcome_r"] for r in h1])
    s2 = _mean([r["outcome_r"] for r in h2])
    sign1 = 1 if s1 > 0 else (-1 if s1 < 0 else 0)
    sign2 = 1 if s2 > 0 else (-1 if s2 < 0 else 0)
    return "stable" if sign1 == sign2 else "unstable"


def stack_metrics(before: list[dict[str, Any]], kept: list[dict[str, Any]],
                  removed: list[dict[str, Any]], boundary_fn
                  ) -> dict[str, Any]:
    """Discovery-partition metrics for ONE evaluated stack (§4 + §8)."""
    n_before, n_kept, n_removed = len(before), len(kept), len(removed)
    mean_before = _mean([r["outcome_r"] for r in before])
    mean_kept = _mean([r["outcome_r"] for r in kept])
    delta = mean_kept - mean_before
    inert = n_removed == 0 or abs(delta) < INERT_EPSILON
    per_cell: dict[str, dict[str, Any]] = {}
    for label, group in (("before", before), ("removed", removed), ("kept", kept)):
        for r in group:
            slot = per_cell.setdefault(r["cell_id"], {"cell": r["cell_id"]})
            slot[f"n_{label}"] = slot.get(f"n_{label}", 0) + 1
    per_cell_out = []
    for cell in sorted(per_cell):
        slot = per_cell[cell]
        cell_before = [r for r in before if r["cell_id"] == cell]
        cell_kept = [r for r in kept if r["cell_id"] == cell]
        slot.update({
            "n_before": slot.get("n_before", 0),
            "n_removed": slot.get("n_removed", 0),
            "n_kept": slot.get("n_kept", 0),
            "mean_r_before": round(_mean([r["outcome_r"] for r in cell_before]), 6),
            "mean_r_kept": round(_mean([r["outcome_r"] for r in cell_kept]), 6),
        })
        per_cell_out.append(slot)
    return {
        "n_before": n_before, "n_removed": n_removed, "n_kept": n_kept,
        "mean_r_before": round(mean_before, 6),
        "mean_r_kept": round(mean_kept, 6),
        "expectancy_delta": round(delta, 6),
        "mean_r_gross_kept": round(_mean([r["outcome_r_gross"] for r in kept]), 6),
        "h1_h2_flag": h1_h2_flag(kept, boundary_fn),
        "inert": inert,
        "per_cell": per_cell_out,
    }


def build_stack_record(*, hypothesis_id: str, cycle_id: str, run_id: str,
                       code_commit: str, predicates: list[dict[str, Any]],
                       direction: str, parent_stack_id: str | None,
                       metrics: dict[str, Any], span_refs: list[str],
                       admissibility: dict[str, Any], step: int,
                       candidates_evaluated: int, objective_rank: int | None,
                       status: str) -> dict[str, Any]:
    """One ``ayumi-filter-stack-v1`` record (§8 exact shape; no wall clock)."""
    preds = canonical_predicates(predicates)
    return {
        "schema": STACK_SCHEMA,
        "stack_id": stack_id(preds, hypothesis_id, run_id),
        "hypothesis_id": hypothesis_id,
        "cycle_id": cycle_id,
        "run_id": run_id,
        "code_commit": code_commit,
        "depth": len(preds),
        "direction": direction,
        "predicates": [{"feature": p["feature"], "op": p["op"], "value": p["value"]}
                       for p in preds],
        "parent_stack_id": parent_stack_id,
        "selection": {
            "partition": "discovery",
            "span_refs": list(span_refs),
            "n_before": metrics["n_before"],
            "n_removed": metrics["n_removed"],
            "n_kept": metrics["n_kept"],
            "mean_r_before": metrics["mean_r_before"],
            "mean_r_kept": metrics["mean_r_kept"],
            "expectancy_delta": metrics["expectancy_delta"],
            "mean_r_gross_kept": metrics["mean_r_gross_kept"],
            "h1_h2_flag": metrics["h1_h2_flag"],
            "inert": metrics["inert"],
            "status": status,
            "greedy": {
                "step": step,
                "candidates_evaluated": candidates_evaluated,
                "objective_rank": objective_rank,
                "tie_break": _GREEDY_TIE_BREAK,
            },
        },
        "per_cell": metrics["per_cell"],
        "admissibility": admissibility,
    }

# ---------------------------------------------------------------------------
# greedy forward selection (Q5 ruling)
# ---------------------------------------------------------------------------
def select_stack(*, rows: list[dict[str, Any]], header: dict[str, Any],
                 hypothesis: dict[str, Any], registry: dict[str, Any],
                 out_dir: Path, cycle_id: str, run_id: str,
                 code_commit: str) -> dict[str, Any]:
    """Greedy forward selection on the DISCOVERY partition only (§4, Q5).

    Emits ONE ``ayumi-filter-stack-v1`` record per candidate evaluated at
    each step (winners AND losers, written under
    ``<out_dir>/stacks/<cycle_id>/<hypothesis_id>/``) and returns::

        {"best": record | None, "records": [...], "admissibility": {...},
         "baseline": {n, mean_r}}

    ``best`` is the winning incumbent record, or None when greedy plateaued
    at the empty stack (no candidate beat expectancy_delta 0) — the honest
    no-effective-stack outcome the caller reports as inert/no-stack (§1.7).
    Raises ``SelectionPartitionError`` on selection-side partition violations.
    """
    payload = hypothesis["payload"]
    tup = payload["tuple"]
    direction = tup["direction"]
    span_refs = payload["partitions"]["discovery"]["span_refs"]
    hypothesis_id = hypothesis["hypothesis_id"]

    population = discovery_population(rows, registry, span_refs)
    if not population:
        raise SelectionPartitionError(
            f"hypothesis {hypothesis_id}: discovery population is empty for "
            f"span_refs {span_refs} — selection refuses")
    records = resolve_discovery_records(registry, span_refs)
    per_cell_boundaries = cell_boundary_fn(records)
    cohort_boundary = (P.parse_ts(records[0]["boundary_ts"])
                       if len(records) == 1 else None)

    def boundary_fn(row: dict[str, Any]):
        if cohort_boundary is not None:
            return cohort_boundary
        return per_cell_boundaries(row)

    forced = [dict(p) for p in tup.get("feature_predicates", [])]
    candidates, admissibility = candidate_universe(population, header, forced)
    baseline = {"n": len(population),
                "mean_r": round(_mean([r["outcome_r"] for r in population]), 6)}

    emitted: list[dict[str, Any]] = []
    stack_dir = Path(out_dir) / "stacks" / cycle_id / hypothesis_id
    incumbent: dict[str, Any] | None = None
    incumbent_preds: list[dict[str, Any]] = []

    def emit(preds: list[dict[str, Any]], metrics: dict[str, Any],
             parent: str | None, step: int, total: int, rank: int | None,
             status: str) -> dict[str, Any]:
        record = build_stack_record(
            hypothesis_id=hypothesis_id, cycle_id=cycle_id, run_id=run_id,
            code_commit=code_commit, predicates=preds, direction=direction,
            parent_stack_id=parent, metrics=metrics, span_refs=span_refs,
            admissibility=admissibility, step=step,
            candidates_evaluated=total, objective_rank=rank, status=status)
        A.write_json_atomic(stack_dir / f"stack-{record['stack_id']}.json", record)
        A.write_checksum_sidecar(stack_dir / f"stack-{record['stack_id']}.json")
        emitted.append(record)
        return record

    for depth in range(1, MAX_DEPTH + 1):
        incumbent_keys = {
            json.dumps(p, sort_keys=True)
            for p in canonical_predicates(incumbent_preds)}
        extensions: list[list[dict[str, Any]]] = []
        seen_ext: set[str] = set()
        for cand in candidates:
            extra = {"feature": cand["feature"], "op": cand["op"],
                     "value": cand["value"]}
            cand_key = json.dumps(extra, sort_keys=True)
            if cand_key in incumbent_keys:
                continue
            preds = canonical_predicates(incumbent_preds + [extra])
            preds_key = json.dumps(preds, sort_keys=True)
            if preds_key in seen_ext:
                continue
            seen_ext.add(preds_key)
            extensions.append(preds)
        if not extensions:
            break

        evaluated: list[tuple[list[dict[str, Any]], dict[str, Any]]] = []
        for preds in extensions:
            kept, removed = apply_stack(population, preds, direction)
            evaluated.append(
                (preds, stack_metrics(population, kept, removed, boundary_fn)))

        eligible = [(preds, m) for preds, m in evaluated
                    if m["n_kept"] >= SELECTION_MIN_KEPT and not m["inert"]]
        eligible.sort(key=lambda pm: (
            -pm[1]["expectancy_delta"], -pm[1]["n_kept"],
            stack_id(pm[0], hypothesis_id, run_id)))
        rank_by_preds = {
            json.dumps(preds, sort_keys=True): rank
            for rank, (preds, _m) in enumerate(eligible, 1)}
        incumbent_delta = (incumbent["selection"]["expectancy_delta"]
                           if incumbent else 0.0)
        winner_key = None
        if eligible and eligible[0][1]["expectancy_delta"] > incumbent_delta:
            winner_key = json.dumps(eligible[0][0], sort_keys=True)

        total = len(extensions)
        winner_record = None
        for preds, metrics in evaluated:
            key = json.dumps(preds, sort_keys=True)
            if metrics["n_kept"] < SELECTION_MIN_KEPT:
                status = "below-selection-minimum"
            elif key == winner_key:
                status = f"winner-at-step-{depth}"
            else:
                status = "evaluated"
            record = emit(preds, metrics,
                          incumbent["stack_id"] if incumbent else None,
                          depth, total, rank_by_preds.get(key), status)
            if key == winner_key:
                winner_record = record

        if winner_record is None:
            break  # greedy plateau (Q5): no candidate beats the incumbent
        incumbent = winner_record
        incumbent_preds = canonical_predicates(winner_record["predicates"])

    return {
        "best": incumbent,
        "records": emitted,
        "admissibility": admissibility,
        "baseline": baseline,
    }
