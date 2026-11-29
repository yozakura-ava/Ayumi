"""Unit tests for :mod:`risk.ftmo_admission` — card 8a6bfa72.

Named assertions required by the build checklist:

* The admission gate REFUSES a non-qualified strategy with per-gate
  reasons (each gate individually failing, and all gates failing at
  once — reasons are data, never exceptions).
* The qualified path ADMITS.
* Two breach-days in the window fail at tolerance 1 (a daily-loss-limit
  hit IS a breach-day — wired to the overlay's
  :func:`risk.ftmo_practice_overlay.is_breach_day`).
* A missing tournament record is refused — absence is not a pass.
* The interim :const:`GATED_NO_QUALIFIED_CANDIDATES` state is
  reportable: roster live since ~2026-11-18, nothing reaches the
  survival floor before ~2026-12-08 — the practice account STARTS
  GATED, an honest named state.
"""

from __future__ import annotations

import pytest
from risk import ftmo_params
from risk.ftmo_admission import (
    BREACH_DAYS_ALLOWED,
    FAMILIES,
    GATE_BREACH_TOLERANCE,
    GATE_FAMILY_RANK,
    GATE_SURVIVAL,
    GATE_TOURNAMENT,
    PROMOTION_RULE_VERSION,
    STATE_GATED_NO_QUALIFIED_CANDIDATES,
    STATE_QUALIFIED_CANDIDATES_AVAILABLE,
    SURVIVAL_DAYS_MIN,
    TOURNAMENT_WINDOWS_REQUIRED,
    TOURNAMENT_WINDOWS_TOTAL,
    AdmissionDecision,
    PracticeAdmissionReport,
    PromotionCandidate,
    evaluate_candidate,
    evaluate_practice_account_admission,
    family_rank_cutoff,
)
from risk.ftmo_practice_overlay import is_breach_day

BASE = ftmo_params.FTMO_REFERENCE_ACCOUNT_SIZE


def _qualified(strategy_id="strat-qualified", **overrides) -> PromotionCandidate:
    """A candidate passing every promotion-rule v1.0 gate."""
    fields = dict(
        strategy_id=strategy_id,
        family="kz-adx",
        demo_days_survived=SURVIVAL_DAYS_MIN + 5,
        breach_days=0,
        family_size=4,
        family_rank_by_pf=1,
        tournament_windows_passed=4,
        tournament_windows_total=TOURNAMENT_WINDOWS_TOTAL,
        tournament_overall_pass=True,
        costed_pf=1.3,
    )
    fields.update(overrides)
    return PromotionCandidate(**fields)


# ─────────────────────────────────────────────────────────────────────────────
# Qualified path admits
# ─────────────────────────────────────────────────────────────────────────────
def test_qualified_candidate_is_admitted():
    decision = evaluate_candidate(_qualified())
    assert isinstance(decision, AdmissionDecision)
    assert decision.admitted is True
    assert decision.refusals == ()
    assert decision.rule_version == PROMOTION_RULE_VERSION == "v1.0"
    # §1 gate 3 preference carried as data, never a gate:
    assert decision.preferences == {"costed_pf": 1.3}


def test_costed_pf_preference_alone_never_gates():
    below_one = evaluate_candidate(_qualified(costed_pf=0.7))
    assert below_one.admitted is True


# ─────────────────────────────────────────────────────────────────────────────
# Non-qualified strategy refused with per-gate reasons (as data)
# ─────────────────────────────────────────────────────────────────────────────
def test_non_qualified_candidate_refused_with_all_gate_reasons():
    candidate = _qualified(
        strategy_id="strat-unqualified",
        demo_days_survived=10,          # below the survival floor
        breach_days=2,                  # tolerance is 1 — 2 = fail
        family_rank_by_pf=4,            # bottom of a 4-member family
        tournament_windows_passed=None,
        tournament_windows_total=None,
        tournament_overall_pass=None,   # no tournament record
    )
    decision = evaluate_candidate(candidate)
    assert decision.admitted is False
    failed_gates = {r.gate for r in decision.refusals}
    assert failed_gates == {
        GATE_SURVIVAL,
        GATE_BREACH_TOLERANCE,
        GATE_FAMILY_RANK,
        GATE_TOURNAMENT,
    }
    assert len(decision.refusals) == 4
    for refusal in decision.refusals:
        assert refusal.observed is not None  # reasons are data, not prose-only


def test_each_gate_fails_individually_with_reason_data():
    cases = [
        (
            _qualified(strategy_id="young", demo_days_survived=SURVIVAL_DAYS_MIN - 1),
            GATE_SURVIVAL,
        ),
        (
            _qualified(strategy_id="breacher", breach_days=BREACH_DAYS_ALLOWED + 1),
            GATE_BREACH_TOLERANCE,
        ),
        (
            _qualified(
                strategy_id="bottom-rank", family_rank_by_pf=4, family_size=4
            ),
            GATE_FAMILY_RANK,
        ),
        (
            _qualified(
                strategy_id="no-tournament",
                tournament_windows_passed=None,
                tournament_windows_total=None,
                tournament_overall_pass=None,
            ),
            GATE_TOURNAMENT,
        ),
    ]
    for candidate, gate in cases:
        decision = evaluate_candidate(candidate)
        assert decision.admitted is False, candidate.strategy_id
        assert [r.gate for r in decision.refusals] == [gate], candidate.strategy_id


def test_survival_refusal_reports_observed_vs_required():
    decision = evaluate_candidate(_qualified(demo_days_survived=19))
    (refusal,) = decision.refusals
    assert refusal.gate == GATE_SURVIVAL
    assert refusal.observed == 19
    assert refusal.required == SURVIVAL_DAYS_MIN == 20


# ─────────────────────────────────────────────────────────────────────────────
# Breach-day tolerance (1 per window; 2 = fail; daily-loss hit = breach-day)
# ─────────────────────────────────────────────────────────────────────────────
def test_two_breach_days_fail_even_with_long_survival():
    decision = evaluate_candidate(
        _qualified(demo_days_survived=SURVIVAL_DAYS_MIN * 2, breach_days=2)
    )
    assert decision.admitted is False
    (refusal,) = decision.refusals
    assert refusal.gate == GATE_BREACH_TOLERANCE
    assert refusal.observed == 2
    assert refusal.required == BREACH_DAYS_ALLOWED == 1


def test_one_breach_day_is_within_tolerance():
    decision = evaluate_candidate(_qualified(breach_days=BREACH_DAYS_ALLOWED))
    assert decision.admitted is True


def test_breach_day_predicate_wired_to_overlay_semantics():
    """The overlay's daily-loss boundary IS the breach-day predicate."""
    loss_at_limit = -(BASE * ftmo_params.FTMO_DAILY_DD_LIMIT_PCT)  # −$300 on $10K
    under_limit = -(BASE * ftmo_params.FTMO_DAILY_DD_LIMIT_PCT - 0.01)
    assert is_breach_day(loss_at_limit, BASE) is True
    assert is_breach_day(under_limit, BASE) is False

    # A window with two boundary-hit days fails the candidate at tolerance 1.
    decision = evaluate_candidate(
        _qualified(demo_days_survived=30, breach_days=2)
    )
    assert decision.admitted is False
    assert decision.refusals[0].gate == GATE_BREACH_TOLERANCE


# ─────────────────────────────────────────────────────────────────────────────
# Tournament gate (strict): >= 3/5 windows + overall pass; absence ≠ pass
# ─────────────────────────────────────────────────────────────────────────────
def test_missing_tournament_record_is_refused_not_passed():
    decision = evaluate_candidate(
        _qualified(
            tournament_windows_passed=None,
            tournament_windows_total=None,
            tournament_overall_pass=None,
        )
    )
    assert decision.admitted is False
    (refusal,) = decision.refusals
    assert refusal.gate == GATE_TOURNAMENT
    assert refusal.observed == "no_record"


@pytest.mark.parametrize(
    "passed, total, overall, admitted",
    [
        (TOURNAMENT_WINDOWS_REQUIRED, TOURNAMENT_WINDOWS_TOTAL, True, True),
        (TOURNAMENT_WINDOWS_REQUIRED - 1, TOURNAMENT_WINDOWS_TOTAL, True, False),
        (TOURNAMENT_WINDOWS_TOTAL, TOURNAMENT_WINDOWS_TOTAL, False, False),
    ],
)
def test_tournament_window_and_overall_semantics(passed, total, overall, admitted):
    decision = evaluate_candidate(
        _qualified(
            tournament_windows_passed=passed,
            tournament_windows_total=total,
            tournament_overall_pass=overall,
        )
    )
    assert decision.admitted is admitted


def test_partial_tournament_record_is_a_data_error():
    with pytest.raises(ValueError):
        _qualified(
            tournament_windows_passed=3,
            tournament_windows_total=None,
            tournament_overall_pass=None,
        )  # partial record: passed set, total/overall dropped


# ─────────────────────────────────────────────────────────────────────────────
# Family rank: top-half floor cutoff, arithmetic reported in refusal data
# ─────────────────────────────────────────────────────────────────────────────
def test_family_rank_cutoff_is_floor_of_half():
    assert family_rank_cutoff(4) == 2
    assert family_rank_cutoff(3) == 1  # documented small-family edge case
    assert family_rank_cutoff(2) == 1
    assert family_rank_cutoff(1) == 0


def test_family_rank_at_floor_cutoff_passes_in_three_member_family():
    decision = evaluate_candidate(
        _qualified(family_size=3, family_rank_by_pf=1)
    )
    assert decision.admitted is True


def test_family_rank_below_floor_cutoff_refused_with_arithmetic():
    decision = evaluate_candidate(
        _qualified(strategy_id="rank2of3", family_size=3, family_rank_by_pf=2)
    )
    assert decision.admitted is False
    (refusal,) = decision.refusals
    assert refusal.gate == GATE_FAMILY_RANK
    assert refusal.observed == {"rank": 2, "family_size": 3, "cutoff": 1}


def test_single_member_family_is_floored_out_and_reports_it():
    """Signed floor semantics applied as written — reported, not invented."""
    decision = evaluate_candidate(
        _qualified(strategy_id="lone-wolf", family_size=1, family_rank_by_pf=1)
    )
    assert decision.admitted is False
    (refusal,) = decision.refusals
    assert refusal.gate == GATE_FAMILY_RANK
    assert refusal.observed == {"rank": 1, "family_size": 1, "cutoff": 0}


def test_families_match_the_signed_rule():
    assert FAMILIES == ("kz-adx", "dc-rsi")


# ─────────────────────────────────────────────────────────────────────────────
# Interim gated state — the practice account STARTS GATED
# ─────────────────────────────────────────────────────────────────────────────
def test_interim_gated_no_qualified_candidates_state_is_reportable():
    """Roster live since ~2026-11-18: nobody reaches the floor before ~Dec 8."""
    young_a = _qualified(
        strategy_id="roster-day-6",
        demo_days_survived=6,
        family="dc-rsi",
        family_size=5,
        family_rank_by_pf=3,
        tournament_windows_passed=None,
        tournament_windows_total=None,
        tournament_overall_pass=None,
    )
    young_b = _qualified(
        strategy_id="roster-day-11",
        demo_days_survived=11,
        family_size=2,
        family_rank_by_pf=2,
        tournament_windows_passed=None,
        tournament_windows_total=None,
        tournament_overall_pass=None,
    )
    report = evaluate_practice_account_admission([young_a, young_b])
    assert isinstance(report, PracticeAdmissionReport)
    assert report.state == STATE_GATED_NO_QUALIFIED_CANDIDATES
    assert report.admitted_strategy_ids == ()
    assert report.rule_version == PROMOTION_RULE_VERSION
    # Refusal reasons remain inspectable per candidate — honest state, not silence.
    by_id = {d.strategy_id: d for d in report.decisions}
    assert by_id["roster-day-6"].refusals[0].gate == GATE_SURVIVAL
    assert by_id["roster-day-6"].refusals[0].observed == 6
    assert by_id["roster-day-11"].refusals[0].observed == 11


def test_qualified_roster_reports_candidates_available():
    qualified = _qualified()
    young = _qualified(strategy_id="roster-day-2", demo_days_survived=2)
    report = evaluate_practice_account_admission([qualified, young])
    assert report.state == STATE_QUALIFIED_CANDIDATES_AVAILABLE
    assert report.admitted_strategy_ids == ("strat-qualified",)


def test_empty_roster_starts_gated():
    report = evaluate_practice_account_admission([])
    assert report.state == STATE_GATED_NO_QUALIFIED_CANDIDATES
    assert report.decisions == ()
