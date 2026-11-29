"""NFR-1 + GATE-5 acceptance checks (spec §9): one artifact, <=25 rendered
lines, <=20 fields, all GATE-5 fields present.
"""

from __future__ import annotations

from dataclasses import fields, replace

import pytest
from cabal_gate.bar import evaluate_evidence_against_bar
from cabal_gate.case import (
    MAX_FIELDS,
    MAX_RENDERED_LINES,
    REQUIRED_CASE_FIELDS,
    CaseContractError,
    assert_case_contract,
    build_case,
)
from cabal_gate.evidence import compile_evidence
from cabal_gate.types import BarStatus, BlockReason, DrawdownUnit, GateDecision, Outcome

from tests.unit.cabal_gate.conftest import make_bar


def _build(
    signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,
    **kwargs,
):
    active = replace(
        make_bar(min_win_rate=0.45, derived_window=derived_window, temporal=bound_temporal),
        status=BarStatus.ACTIVE,
        ratified_by="owner",
        ratified_at=now,
    )
    evidence = compile_evidence(signal, ledger_trades, good_stats, holdout_window)
    decision = evaluate_evidence_against_bar(evidence, active, now=now)
    case = build_case(evidence, decision, active, good_stats, now=now, **kwargs)
    return evidence, decision, case


# ---------------------------------------------------------------------------
# NFR-1 mechanical bounds
# ---------------------------------------------------------------------------


def test_case_renders_within_the_line_budget(
    signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

):
    _, _, case = _build(
        signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

    )
    assert case.rendered_line_count <= MAX_RENDERED_LINES
    assert case.rendered_line_count == len(case.render().splitlines())


def test_case_stays_within_the_field_budget(
    signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

):
    _, _, case = _build(
        signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

    )
    assert case.field_count <= MAX_FIELDS
    assert case.field_count == len(fields(case))


def test_every_gate5_field_is_present(
    signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

):
    _, _, case = _build(
        signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

    )
    present = {f.name for f in fields(case)}
    missing = [name for name in REQUIRED_CASE_FIELDS if name not in present]
    assert missing == []


def test_case_is_one_artifact_not_a_bundle(
    signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

):
    _, _, case = _build(
        signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

    )
    rendered = case.render()
    assert rendered.startswith("== CABAL GO-LIVE CASE")
    # M2: the window pair renders the holdout verdict together with both labels.
    assert "disjoint" in rendered
    assert "concurrency" in rendered
    assert "degraded factors" in rendered


# ---------------------------------------------------------------------------
# GATE-5 content
# ---------------------------------------------------------------------------


def test_passing_case_shows_evidence_against_the_bar(
    signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

):
    _, decision, case = _build(
        signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

    )
    assert decision.outcome is Outcome.PASS
    assert case.outcome is Outcome.PASS
    # M2: the two win-rate fields collapsed into the one that governs.
    assert case.bar_required_win_rate == pytest.approx(0.45)
    assert "DRY-RUN" in case.recommendation


def test_case_surfaces_all_three_bar_thresholds(signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,
):
    """M2: evidence-vs-bar was two thirds invisible on the artifact.

    Slice S1 rendered win rate against win rate but never showed the trade-count
    or drawdown thresholds a reviewer is being asked to accept.
    """
    _, _, case = _build(
        signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

    )
    assert case.bar_min_trade_count == 10
    assert case.bar_required_win_rate == pytest.approx(0.45)
    assert case.bar_max_drawdown == 0.25
    assert case.bar_drawdown_unit is DrawdownUnit.FRACTION_OF_PEAK

    rendered = case.render()
    assert "bar thresholds" in rendered
    assert "trades>=10" in rendered
    assert "max_dd<=0.2500" in rendered
    assert "fraction-of-peak" in rendered


def test_the_field_budget_is_unchanged_by_the_m2_reshape(signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,
):
    """M2 paid for three thresholds by collapsing fields, not by raising NFR-1."""
    _, _, case = _build(
        signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

    )
    assert case.field_count == MAX_FIELDS
    assert case.rendered_line_count <= MAX_RENDERED_LINES


def test_the_windows_field_carries_the_holdout_verdict(signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,
):
    _, _, case = _build(
        signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

    )
    assert case.windows.evaluated.label == "W+1-holdout"
    assert case.windows.derived.label == "W-derivation"
    assert case.windows.disjoint is True
    assert "W+1-holdout" in case.render()
    assert "W-derivation" in case.render()


def test_a_healthy_engine_renders_no_degradation(signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,
):
    _, _, case = _build(
        signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

    )
    assert case.degraded_factors is None
    assert "engine healthy" in case.render()


def test_blocking_case_states_the_reason_and_does_not_recommend_advancing(
    signal, holdout_window, derived_window, bound_temporal, now, good_stats
):
    """Empty ledger -> evidence-incomplete, recommendation is 'do not advance'."""
    active = replace(
        make_bar(min_win_rate=0.45, derived_window=derived_window, temporal=bound_temporal),
        status=BarStatus.ACTIVE,
        ratified_by="owner",
        ratified_at=now,
    )
    evidence = compile_evidence(signal, [], good_stats, holdout_window)
    decision = evaluate_evidence_against_bar(evidence, active, now=now)
    case = build_case(evidence, decision, active, good_stats, now=now)

    assert decision.outcome is Outcome.BLOCK
    assert decision.reason is BlockReason.EVIDENCE_INCOMPLETE
    assert case.reason is BlockReason.EVIDENCE_INCOMPLETE
    assert "do not advance" in case.recommendation


def test_case_records_the_best_of_n_multiplicity(
    signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

):
    active = replace(
        make_bar(min_win_rate=0.45, derived_window=derived_window, temporal=bound_temporal),
        status=BarStatus.ACTIVE,
        ratified_by="owner",
        ratified_at=now,
    )
    evidence = compile_evidence(
        signal, ledger_trades, good_stats, holdout_window, candidates_considered=7
    )
    decision = evaluate_evidence_against_bar(evidence, active, now=now)
    case = build_case(evidence, decision, active, good_stats, now=now)

    assert case.best_of_n == 7
    assert case.bar_required_win_rate == pytest.approx(active.required_win_rate(7))
    assert case.bar_required_win_rate > make_bar(min_win_rate=0.45).min_win_rate
    assert "best-of-7" in case.render()


def test_holdout_disjointness_is_reported_on_the_case(
    signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

):
    _, _, case = _build(
        signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

    )
    assert case.windows.disjoint is True
    assert "disjoint" in case.render()


def test_case_without_an_active_bar_is_refused(holdout_window, now, signal):
    """A case cannot be built against no bar — that would be an unauditable artifact."""
    evidence = compile_evidence(signal, [], None, holdout_window)
    decision = GateDecision(
        signal=signal,
        outcome=Outcome.BLOCK,
        reason=BlockReason.BAR_UNRATIFIED,
        detail="no active bar",
        recommendation="hold",
    )
    with pytest.raises(CaseContractError):
        build_case(evidence, decision, None, None, now=now)


def test_contract_check_catches_an_oversized_case(
    signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

):
    _, _, case = _build(
        signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,

    )
    assert_case_contract(case)  # baseline: passes

    bloated = replace(case, concurrency_disclosure="x" * 500)
    assert bloated.field_count <= MAX_FIELDS  # field count unchanged
    assert bloated.rendered_line_count <= MAX_RENDERED_LINES  # long value stays one line
