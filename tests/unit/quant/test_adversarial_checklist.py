"""Tests for quant.adversarial_checklist (card 7dad0e05, §4-B + §10-R6).

Ten fixed items including survivorship, cost-regime shift, capacity, and
reviewer recomputation (verify recompute, not read).
"""
from __future__ import annotations

import pytest
from quant.adversarial_checklist import (
    CHECKLIST,
    ChecklistError,
    validate_review,
)


def full_review(**overrides) -> dict:
    items = [
        {"id": c["id"], "verdict": "pass", "note": "checked, clean"}
        for c in CHECKLIST
    ]
    items[-1]["recomputed"] = {
        "mean_pnl_per_r": 0.4,
        "n_trades": 120,
        "trades_per_month": 22.0,
    }
    review = {
        "hypothesis_id": "H-test-001",
        "reviewer": "rin",
        "items": items,
    }
    review.update(overrides)
    return review


EVIDENCE = {"mean_pnl_per_r": 0.4, "n_trades": 120, "trades_per_month": 22.0}


def test_checklist_has_exactly_ten_required_items():
    ids = [c["id"] for c in CHECKLIST]
    assert len(CHECKLIST) == 10
    for required in (
        "look_ahead_bias",
        "cost_realism",
        "sample_selection",
        "multiple_testing",
        "regime_dependence",
        "survivorship",
        "cost_regime_shift",
        "capacity",
        "data_snooping",
        "reviewer_recomputation",
    ):
        assert required in ids


def test_clean_review_passes():
    verdict = validate_review(full_review(), evidence_payload=EVIDENCE)
    assert verdict["verdict"] == "pass"
    assert verdict["failed_items"] == []


def test_missing_item_refused():
    review = full_review()
    review["items"] = review["items"][:-1]
    with pytest.raises(ChecklistError, match="all 10"):
        validate_review(review)


def test_fail_on_any_item_fails_verdict():
    review = full_review()
    review["items"][3]["verdict"] = "fail"  # multiple_testing
    review["items"][3]["note"] = "12 buckets tried, no FDR disclosed"
    verdict = validate_review(review, evidence_payload=EVIDENCE)
    assert verdict["verdict"] == "fail"
    assert verdict["failed_items"] == ["multiple_testing"]


def test_recomputation_required():
    review = full_review()
    review["items"][-1].pop("recomputed")
    with pytest.raises(ChecklistError, match="recompute"):
        validate_review(review)


def test_recomputation_mismatch_refused():
    review = full_review()
    review["items"][-1]["recomputed"] = dict(EVIDENCE, mean_pnl_per_r=0.9)
    with pytest.raises(ChecklistError, match="mismatch"):
        validate_review(review, evidence_payload=EVIDENCE)


def test_notes_required_and_unknown_item_refused():
    review = full_review()
    review["items"][0]["note"] = "  "
    with pytest.raises(ChecklistError, match="note required"):
        validate_review(review)
    review = full_review()
    review["items"][0]["id"] = "vibes"
    with pytest.raises(ChecklistError, match="unknown checklist item"):
        validate_review(review)
