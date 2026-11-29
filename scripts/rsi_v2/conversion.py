"""B3 conversion evaluation: paired same-cell comparison, clauses C1..C6 (§7).

EVALUATION PARTITION ONLY (RSI2-14): this module reads ONLY the locked
eligibility population (the comparison's BEFORE side, frozen at cycle start
by ``rsi_v2.eligibility``) and derives the AFTER side by remove-only
composition of the selected stack — a separate code path from
``rsi_v2.filterlab``'s discovery-side selection reader (the firewall is
structural: this module never imports filterlab; stacks cross as data).

Verdict classes (§7):
* ``CONVERTED``        — C1..C6 all PASS;
* ``NOT-CONVERTED``    — clause failures (recorded mortality, never dropped);
* ``INERT``            — decided upstream (no evaluation read happens here);
* ``HALT``             — C5 floor drift, C6 lock violation, partition
  violation → cycle block + defect card (exceptions raised, the caller
  records the HALT row and stops the cycle).

Spec verbatim (RSI2-7): "A conversion = paired same-cell comparison where
OOS expectancy on the evaluation partition flips negative→positive with
Δ ≥ +0.10R, floors intact (R:R floor hash unchanged), ≥30 OOS trades, on an
eligibility population locked at cycle start."
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from rsi_v2 import eligibility as E
from rsi_v2 import partitions as P
from rsi_v2.backlog_intake import MINIMUM_EFFECT_R_FLOOR
from rsi_v2.mining import AXIS_VALUE_FIELD

#: C4 — the filtered population is the claim's denominator (Q3 ruling).
MIN_OOS_TRADES = 30

CLAUSE_KEYS = (
    "C1_paired_same_cell",
    "C2_flip_negative_to_positive",
    "C3_min_effect_delta_ge_0_10R",
    "C4_oos_trades_ge_30",
    "C5_floors_intact",
    "C6_eligibility_locked",
)


class FloorDriftError(RuntimeError):
    """C5: the Owner-owned R:R floor changed mid-cycle — HALT + defect
    (Q7 ruling: invalidates every in-flight conversion, not a mortality row)."""


class ConversionStructuralError(RuntimeError):
    """C1's structural subset violation — impossible for remove-only
    composition; if raised it is a defect, never a verdict."""


# ---------------------------------------------------------------------------
# after-side derivation (local remove-only composition; stacks as data)
# ---------------------------------------------------------------------------
def _row_value(row: dict[str, Any], feature: str) -> Any:
    return row["features"].get(AXIS_VALUE_FIELD[feature])


def _matches(row: dict[str, Any], pred: dict[str, Any]) -> bool:
    value = _row_value(row, pred["feature"])
    return value == pred["value"] if pred["op"] == "==" else value != pred["value"]


def apply_stack(before: list[dict[str, Any]], stack: dict[str, Any],
                ) -> list[dict[str, Any]]:
    """Derive the AFTER population from the stack record (remove-only).

    direction=loser removes matching rows; direction=survivor (Q10) removes
    the complement. The subset invariant is asserted — a violation here is a
    defect (``ConversionStructuralError``), never silently tolerated.
    """
    preds = stack["predicates"]
    direction = stack["direction"]
    if direction not in ("loser", "survivor"):
        raise ConversionStructuralError(
            f"stack direction {direction!r} not in ('loser', 'survivor')")
    before_ids = {r["trade_id"] for r in before}
    kept = []
    for row in before:
        matched = all(_matches(row, p) for p in preds)
        if matched if direction == "survivor" else not matched:
            kept.append(row)
    kept_ids = {r["trade_id"] for r in kept}
    if not kept_ids <= before_ids or len(kept) + (len(before) - len(kept)) != len(before):
        raise ConversionStructuralError(
            "after-population is not a subset of the locked before-population "
            "— remove-only composition is violated (defect)")
    return kept


# ---------------------------------------------------------------------------
# means + halves disclosure (net outcome_r is THE expectancy — Q1; gross alongside)
# ---------------------------------------------------------------------------
def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else float("nan")


def _side_body(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"n": len(rows),
            "mean_r": round(_mean([r["outcome_r"] for r in rows]), 6),
            "mean_r_gross": round(_mean([r["outcome_r_gross"] for r in rows]), 6)}


def _halves_flag(rows: list[dict[str, Any]]) -> str:
    """Mining-consistent halves flag over the side's own entry range
    (disclosed only — halves on OOS evaluation are a diagnostic)."""
    if not rows:
        return "insufficient-halves"
    entries = [P.parse_ts(r["entry_ts"]) for r in rows]
    boundary, _iso = P.discovery_boundary(min(entries).isoformat(),
                                          max(entries).isoformat())
    h1 = [r for r in rows if P.assign_half(r["entry_ts"], boundary) == "H1"]
    h2 = [r for r in rows if P.assign_half(r["entry_ts"], boundary) == "H2"]
    if len(h1) < MIN_OOS_TRADES or len(h2) < MIN_OOS_TRADES:
        return "insufficient-halves"
    s1 = _mean([r["outcome_r"] for r in h1])
    s2 = _mean([r["outcome_r"] for r in h2])
    sign1 = 1 if s1 > 0 else (-1 if s1 < 0 else 0)
    sign2 = 1 if s2 > 0 else (-1 if s2 < 0 else 0)
    return "stable" if sign1 == sign2 else "unstable"


# ---------------------------------------------------------------------------
# the six clauses (each explicit + unit-testable, §7)
# ---------------------------------------------------------------------------
def evaluate(*, tft_dir: Path, hypothesis: dict[str, Any], lock: dict[str, Any],
             lock_path, stack: dict[str, Any], registry_path,
             rr_floor_hash: str | None = None) -> dict[str, Any]:
    """Run ONE conversion attempt. Returns the §9 attempt body (clauses,
    paired_comparison, verdict, failure_reason). HALT-class violations raise:
    ``P.PartitionError`` (§5 conversion-side gate), ``E.EligibilityLockError``
    (C6), ``FloorDriftError`` (C5).
    """
    hypothesis_id = hypothesis["hypothesis_id"]

    # -- §5 conversion-side partition gate: re-check disjointness against the
    #    CURRENT registry (it may have grown mid-cycle) BEFORE reading rows.
    registry = P.load_registry(registry_path)
    for src in lock["evaluation_sources"]:
        conflicts = P.evaluation_conflicts(registry, (src["window"][0], src["window"][1]))
        if conflicts:
            named = "; ".join(f"{c['cohort']}/{c['cell'] or 'cohort-span'} "
                              f"[{c['start']} .. {c['end']}] (batch {c['batch_id']})"
                              for c in conflicts)
            raise P.PartitionError(
                f"evaluation window {src['window']} intersects registry "
                f"span(s): {named} — partition violation at conversion "
                "(RSI2-14/§8 L136: per-cell HALT → cycle block; the "
                "overlapping span is named)")

    # -- C5 floors intact (before the comparison: a drift invalidates it all)
    registered_floor = (hypothesis["payload"]["partitions"]["registration"]
                        ["frozen_gates"]["rr_floor_hash"])
    current_floor = rr_floor_hash or E.compute_rr_floor_hash()
    if current_floor != registered_floor:
        raise FloorDriftError(
            f"R:R floor hash changed mid-cycle: registered {registered_floor!r} "
            f"!= current {current_floor!r} — HALT + defect (Owner-owned config "
            "event; every in-flight conversion is invalidated, Q7)")

    # -- C6 eligibility locked (re-derive + artifact + registry growth)
    rows = E.verify_lock(lock, tft_dir=tft_dir, registry_path=registry_path)
    before = rows

    # -- paired same-cell evaluation
    after = apply_stack(before, stack)
    before_body, after_body = _side_body(before), _side_body(after)
    delta = round(after_body["mean_r"] - before_body["mean_r"], 6)
    before_cells = sorted({r["cell_id"] for r in before})
    after_cells = sorted({r["cell_id"] for r in after})
    after_ids = {r["trade_id"] for r in after}
    before_ids = {r["trade_id"] for r in before}
    lock_cells = sorted(lock["members"])

    paired = {
        "cell_set": after_cells,
        "before": before_body,
        "after": after_body,
        "delta_r": delta,
        "after_subset_of_before": after_ids <= before_ids,
        "h1_h2_disclosure": {"before": _halves_flag(before),
                             "after": _halves_flag(after)},
    }

    clauses = {key: "FAIL" for key in CLAUSE_KEYS}
    clauses["C5_floors_intact"] = "PASS"      # reached here == floors verified
    clauses["C6_eligibility_locked"] = "PASS"  # reached here == lock verified
    failure = None

    # C1 paired same-cell: same cells (before/after/lock), remove-only subset.
    if not (after_ids <= before_ids):  # pragma: no cover — defect, not a verdict
        raise ConversionStructuralError(
            "C1 structural violation: after ⊄ before (defect)")
    if before_cells == after_cells == lock_cells:
        clauses["C1_paired_same_cell"] = "PASS"
    elif failure is None:
        failure = (f"C1 cell sets differ (unpaired): before={before_cells} "
                   f"after={after_cells} lock={lock_cells}")

    # C2 flip negative→positive (strict; boundary cases are NOT-CONVERTED)
    if before_body["mean_r"] < 0 and after_body["mean_r"] > 0:
        clauses["C2_flip_negative_to_positive"] = "PASS"
    elif failure is None:
        failure = (f"C2 no flip: mean_r before {before_body['mean_r']} → after "
                   f"{after_body['mean_r']} (strict negative→positive required)")

    # C3 minimum effect Δ ≥ +0.10R (inclusive at exactly +0.10R)
    if delta >= MINIMUM_EFFECT_R_FLOOR:
        clauses["C3_min_effect_delta_ge_0_10R"] = "PASS"
    elif failure is None:
        failure = (f"C3 delta {delta} < {MINIMUM_EFFECT_R_FLOOR} "
                   "(conversion minimum-effect boundary, §9 L144)")

    # C4 ≥30 OOS trades on the after population; a thin BEFORE side fails the
    # clause too (thin-baseline, Q3) — the comparison is underpowered.
    if before_body["n"] < MIN_OOS_TRADES:
        if failure is None:
            failure = (f"C4 thin baseline: n_before {before_body['n']} < "
                       f"{MIN_OOS_TRADES}")
    elif after_body["n"] >= MIN_OOS_TRADES:
        clauses["C4_oos_trades_ge_30"] = "PASS"
    elif failure is None:
        failure = (f"C4 below minimum: n_after {after_body['n']} < "
                   f"{MIN_OOS_TRADES}")

    verdict = "CONVERTED" if all(v == "PASS" for v in clauses.values()) \
        else "NOT-CONVERTED"
    return {
        "paired_comparison": paired,
        "clauses": clauses,
        "verdict": verdict,
        "failure_reason": failure,
        "hypothesis_id": hypothesis_id,
        "stack_id": stack["stack_id"],
        "evaluation_partition": lock["evaluation_sources"],
    }
