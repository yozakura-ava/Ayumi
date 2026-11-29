"""Adversarial review checklist (card 7dad0e05, spec §4-B + §10-R6).

A finding may pass to the findings-ledger ONLY after an independent
reviewer agent (§10-R5: separate session/workspace) attacks it on THIS
fixed ten-item checklist and produces a verdict artifact.

R6 additions: survivorship, cost-regime shift, capacity, and item 10
reviewer recomputation — the verifier must RECOMPUTE the headline numbers
from the evidence payload, not merely read the claims (canonical case:
F-mvf20-001 gross-as-costed miss).
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

CHECKLIST_VERSION = "adversarial_checklist_v1"

CHECKLIST: tuple[dict, ...] = (
    {
        "id": "look_ahead_bias",
        "question": "Does any signal, filter, or parameter use information not available at decision time (shifted bars, same-bar fills, full-window statistics)?",
    },
    {
        "id": "cost_realism",
        "question": "Are all reported trades cost-modeled via the pinned screening gate cost model (never gross-as-costed)? Spread/slippage regime realistic for symbol and period?",
    },
    {
        "id": "sample_selection",
        "question": "Was the evaluation window, symbol set, or trade subset chosen after seeing results (cherry-picking)? Were both window halves tested independently?",
    },
    {
        "id": "multiple_testing",
        "question": "How many buckets/variants/configurations were tried before this one surfaced? Was the bucket count disclosed and BH/FDR correction applied where applicable?",
    },
    {
        "id": "regime_dependence",
        "question": "Is the edge concentrated in one vol/trend regime? Does it survive the complement regime and regime transitions?",
    },
    {
        "id": "survivorship",
        "question": "Is the symbol/instrument universe free of survivorship bias (delisted/failed instruments excluded, or results conditioned on today's roster)?",
    },
    {
        "id": "cost_regime_shift",
        "question": "Does the edge survive under a materially higher-cost regime (spread widening, commission change), not just the realized cost path?",
    },
    {
        "id": "capacity",
        "question": "Does the assumed size survive liquidity/capacity constraints at the tested timeframe, or does the edge vanish at tradable volume?",
    },
    {
        "id": "data_snooping",
        "question": "Does the hypothesis (or a near-variant) already appear in prior findings/ledger entries, such that this is a re-test inflating confidence rather than new evidence?",
    },
    {
        "id": "reviewer_recomputation",
        "question": "Did the reviewer independently RECOMPUTE the headline numbers (mean pnl, trade counts, trades/month, half-split edge) from the evidence payload — not just read the claimed values?",
    },
)

VERDICTS = ("pass", "fail")


class ChecklistError(Exception):
    pass


def validate_review(review: Mapping[str, Any], *, evidence_payload: Optional[dict] = None) -> dict:
    """Validate an adversarial-review verdict artifact against the checklist.

    The review must carry, per checklist item: item id, reviewer verdict
    (pass/fail), and a note. Item 10 (reviewer_recomputation) additionally
    requires `recomputed` values; when `evidence_payload` is supplied, the
    reviewer's recomputed headline numbers must MATCH the evidence payload
    (this is the mechanical guard against reading claims as facts).

    Returns a normalized verdict artifact dict; raises ChecklistError on
    any missing/mismatched item.
    """
    items = review.get("items")
    if not isinstance(items, list) or len(items) != len(CHECKLIST):
        raise ChecklistError(
            f"review must address all {len(CHECKLIST)} checklist items, got "
            f"{len(items) if isinstance(items, list) else 'none'}"
        )
    by_id = {}
    for it in items:
        iid = it.get("id")
        if iid not in {c["id"] for c in CHECKLIST}:
            raise ChecklistError(f"unknown checklist item {iid!r}")
        if iid in by_id:
            raise ChecklistError(f"duplicate checklist item {iid!r}")
        if it.get("verdict") not in VERDICTS:
            raise ChecklistError(f"item {iid}: verdict must be one of {VERDICTS}")
        if not str(it.get("note", "")).strip():
            raise ChecklistError(f"item {iid}: reviewer note required")
        by_id[iid] = it

    recomp = by_id["reviewer_recomputation"]
    if not recomp.get("recomputed"):
        raise ChecklistError(
            "reviewer_recomputation: reviewer must supply independently "
            "recomputed headline numbers (§10-R6)"
        )
    if evidence_payload is not None:
        for key, claimed in recomp["recomputed"].items():
            if key not in evidence_payload:
                raise ChecklistError(f"recomputed key {key!r} absent from evidence payload")
            actual = evidence_payload[key]
            try:
                match = abs(float(actual) - float(claimed)) <= 1e-9
            except (TypeError, ValueError):
                match = actual == claimed
            if not match:
                raise ChecklistError(
                    f"recomputation mismatch on {key!r}: evidence={actual!r} "
                    f"reviewer={claimed!r} — headline claims do not reproduce "
                    "(canonical case: F-mvf20-001 gross-as-costed)"
                )

    failed = [it["id"] for it in items if it["verdict"] == "fail"]
    return {
        "checklist": CHECKLIST_VERSION,
        "verdict": "fail" if failed else "pass",
        "failed_items": failed,
        "reviewed_at": review.get("reviewed_at"),
        "reviewer": review.get("reviewer"),
        "hypothesis_id": review.get("hypothesis_id"),
        "items": [dict(it) for it in items],
    }
