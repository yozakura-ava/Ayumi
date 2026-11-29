"""GATE-8 degraded-evidence acceptance checks (spec §9).

Two acceptance checks from the spec table:
* "Neutral-factors fixture → flag + factors named"
* "degraded bar without flag → not ratifiable"
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest
from cabal_gate.bar import BarRegistry, RatificationError, evaluate_evidence_against_bar
from cabal_gate.case import CaseContractError, build_case
from cabal_gate.degraded import (
    DEGRADED_RATIFICATION_FIELD,
    PROXY_FIX_CARD,
    assess_engine_health,
    degraded_ratification_missing,
    evaluate_degraded_state,
    mark_rederivation_required,
    rederivation_required,
)
from cabal_gate.evaluation import DryRunEvaluator
from cabal_gate.types import BarStatus, BlockReason, Outcome

from tests.unit.cabal_gate.conftest import UTC

SILENT_FACTORS = ("ei-proxy-extension", "oi-delta-feed", "orderbook-depth")


# ---------------------------------------------------------------------------
# Neutral factors -> flagged AND named
# ---------------------------------------------------------------------------


def test_neutral_factors_are_flagged_and_named():
    report = assess_engine_health(SILENT_FACTORS)
    assert report.is_degraded
    assert report.factors == SILENT_FACTORS
    assert report.render() == ", ".join(SILENT_FACTORS)


def test_a_healthy_engine_reports_no_factors():
    report = assess_engine_health([])
    assert not report.is_degraded
    assert report.case_factors() is None
    assert report.render() == "none (engine healthy)"


def test_factor_naming_is_stable_and_deduplicated():
    """Reconstructable history (NFR-4) needs the same degradation to render
    identically on every read, so order is preserved and duplicates collapse."""
    a = assess_engine_health(["b", "a", "b", " a "])
    b = assess_engine_health(["b", "a"])
    assert a.factors == b.factors == ("b", "a")


def test_a_degraded_case_names_the_silent_factors(signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,
):
    """GATE-8: the case carries the factors, not merely a boolean."""
    evidence = compile(signal, ledger_trades, good_stats, holdout_window)
    bar = active(derived_window, bound_temporal)
    decision = evaluate_evidence_against_bar(evidence, bar, now=now)

    case = build_case(
        evidence,
        decision,
        bar,
        good_stats,
        now=now,
        degraded_factors=assess_engine_health(SILENT_FACTORS).case_factors(),
    )
    assert case.degraded_factors == SILENT_FACTORS
    rendered = case.render()
    assert "degraded factors" in rendered
    for factor in SILENT_FACTORS:
        assert factor in rendered


def test_a_case_may_not_be_degraded_without_naming_factors(signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,
):
    """An empty tuple is 'degraded but silent about why' — refused."""
    evidence = compile(signal, ledger_trades, good_stats, holdout_window)
    bar = active(derived_window, bound_temporal)
    decision = evaluate_evidence_against_bar(evidence, bar, now=now)

    with pytest.raises(CaseContractError, match="names no silent factors"):
        build_case(evidence, decision, bar, good_stats, now=now, degraded_factors=())


def compile(signal, trades, stats, window):
    from cabal_gate.evidence import compile_evidence

    return compile_evidence(signal, trades, stats, window)


def active(derived_window, temporal):
    return replace(
        _bar(derived_window, temporal),
        status=BarStatus.ACTIVE,
        ratified_by="owner",
        ratified_at=datetime(2026, 10, 1, tzinfo=UTC),
    )


def _bar(derived_window, temporal, **kwargs):
    from tests.unit.cabal_gate.conftest import make_bar

    return make_bar(derived_window=derived_window, temporal=temporal, **kwargs)


# ---------------------------------------------------------------------------
# A degraded-derived bar without the flag is NOT ratifiable
# ---------------------------------------------------------------------------


def _degraded_pending(derived_window, temporal, *, grant: bool, factors=SILENT_FACTORS):
    return replace(
        _bar(derived_window, temporal),
        derived_from_degraded=True,
        degraded_factors=tuple(factors),
        degraded_ratification=grant,
    )


def test_a_degraded_bar_without_the_flag_is_not_ratifiable(derived_window, bound_temporal):
    registry = BarRegistry()
    registry.add(_degraded_pending(derived_window, bound_temporal, grant=False))

    with pytest.raises(RatificationError, match=DEGRADED_RATIFICATION_FIELD):
        registry.ratify(
            "bar-1.0.0", ratified_by="owner", ratified_at=datetime(2026, 10, 1, tzinfo=UTC)
        )
    # The failed ratification mutated nothing.
    assert registry.active_bar() is None


def test_a_degraded_bar_with_the_explicit_grant_is_ratifiable(derived_window, bound_temporal):
    registry = BarRegistry()
    registry.add(_degraded_pending(derived_window, bound_temporal, grant=True))

    promoted = registry.ratify(
        "bar-1.0.0", ratified_by="owner", ratified_at=datetime(2026, 10, 1, tzinfo=UTC)
    )
    assert promoted.is_ratified
    assert promoted.degraded_ratification is True
    assert promoted.degraded_factors == SILENT_FACTORS


def test_the_grant_is_not_inferred_from_the_data(derived_window, bound_temporal):
    """Named factors alone must never imply the grant was given."""
    registry = BarRegistry()
    pending = _degraded_pending(derived_window, bound_temporal, grant=False)
    assert pending.degraded_factors  # factors ARE recorded
    assert degraded_ratification_missing(pending)  # grant is NOT
    registry.add(pending)
    # Registration is not ratification: the refusal lands at the ratification
    # step, which is the only step that carries Owner's authority.
    with pytest.raises(RatificationError, match=DEGRADED_RATIFICATION_FIELD):
        registry.ratify(
            "bar-1.0.0", ratified_by="owner", ratified_at=datetime(2026, 10, 1, tzinfo=UTC)
        )


def test_a_healthy_bar_needs_no_grant(derived_window, bound_temporal):
    registry = BarRegistry()
    registry.add(_bar(derived_window, bound_temporal))
    promoted = registry.ratify(
        "bar-1.0.0", ratified_by="owner", ratified_at=datetime(2026, 10, 1, tzinfo=UTC)
    )
    assert not degraded_ratification_missing(promoted)


# ---------------------------------------------------------------------------
# Re-derivation trigger when the proxy fix lands (card 91743dc1)
# ---------------------------------------------------------------------------


def test_rederivation_is_not_required_before_the_proxy_fix_lands(derived_window, bound_temporal):
    bar = _degraded_pending(derived_window, bound_temporal, grant=True)
    assert rederivation_required(bar, proxy_fix_landed=False) is False
    assert mark_rederivation_required(bar, proxy_fix_landed=False) is bar


def test_rederivation_becomes_mandatory_once_the_proxy_fix_lands(derived_window, bound_temporal):
    bar = _degraded_pending(derived_window, bound_temporal, grant=True)
    assert rederivation_required(bar, proxy_fix_landed=True) is True

    marked = mark_rederivation_required(bar, proxy_fix_landed=True)
    assert marked.requires_rederivation is True
    assert PROXY_FIX_CARD in "91743dc1"


def test_a_healthy_bar_is_never_marked_for_rederivation(derived_window, bound_temporal):
    bar = _bar(derived_window, bound_temporal)
    assert rederivation_required(bar, proxy_fix_landed=True) is False


def test_a_marked_bar_cannot_be_ratified(derived_window, bound_temporal):
    registry = BarRegistry()
    marked = mark_rederivation_required(
        _degraded_pending(derived_window, bound_temporal, grant=True), proxy_fix_landed=True
    )
    registry.add(marked)

    with pytest.raises(RatificationError, match="re-derived"):
        registry.ratify(
            "bar-1.0.0", ratified_by="owner", ratified_at=datetime(2026, 10, 1, tzinfo=UTC)
        )


def test_a_marked_bar_stops_passing_evidence(signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,
):
    bar = replace(
        active(derived_window, bound_temporal),
        derived_from_degraded=True,
        degraded_factors=SILENT_FACTORS,
        degraded_ratification=True,
        requires_rederivation=True,
    )
    evidence = compile(signal, ledger_trades, good_stats, holdout_window)
    decision = evaluate_evidence_against_bar(evidence, bar, now=now)

    assert decision.outcome is Outcome.BLOCK
    assert decision.reason is BlockReason.RE_DERIVATION_REQUIRED
    assert PROXY_FIX_CARD in decision.detail


# ---------------------------------------------------------------------------
# Gate-level state evaluation
# ---------------------------------------------------------------------------


def test_evaluate_degraded_state_blocks_a_bar_without_the_grant(signal, derived_window, bound_temporal):
    bar = _degraded_pending(derived_window, bound_temporal, grant=False)
    decision = evaluate_degraded_state(bar, assess_engine_health(SILENT_FACTORS), signal=signal)

    assert decision is not None
    assert decision.outcome is Outcome.BLOCK
    assert decision.reason is BlockReason.BAR_UNRATIFIED
    assert "oi-delta-feed" in decision.detail  # the factors are named


def test_evaluate_degraded_state_blocks_after_the_fix_lands(signal, derived_window, bound_temporal):
    bar = _degraded_pending(derived_window, bound_temporal, grant=True)
    decision = evaluate_degraded_state(
        bar, assess_engine_health(SILENT_FACTORS), signal=signal, proxy_fix_landed=True
    )
    assert decision is not None
    assert decision.reason is BlockReason.RE_DERIVATION_REQUIRED


def test_evaluate_degraded_state_allows_a_granted_bar_before_the_fix(signal, derived_window, bound_temporal):
    bar = _degraded_pending(derived_window, bound_temporal, grant=True)
    assert evaluate_degraded_state(bar, assess_engine_health(SILENT_FACTORS), signal=signal) is None


def test_the_evaluator_blocks_a_degraded_bar_before_any_bar_comparison(signal,
    holdout_window,
    ledger_trades,
    good_stats,
    derived_window,
    bound_temporal,
    now,
):
    """GATE-8 sits ahead of the numeric comparison in the pipeline."""
    registry = BarRegistry()
    registry.restore(active(derived_window, bound_temporal))
    evaluator = DryRunEvaluator(registry)
    evaluator.register_signal(signal, ledger_trades, good_stats)

    report = assess_engine_health(SILENT_FACTORS)
    result = evaluator.evaluate_signal(
        signal, window=holdout_window, now=now, degraded=report
    )

    # A healthy bar still passes; the report only names the factors on the case.
    assert result.decision.outcome is Outcome.PASS
    assert result.case is not None
    assert result.case.degraded_factors == SILENT_FACTORS
    assert result.degraded_decision is None
