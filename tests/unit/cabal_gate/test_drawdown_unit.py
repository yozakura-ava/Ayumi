"""M1 carry-forward: one drawdown unit semantic, never a silent switch.

Slice S1's ``compute_max_drawdown`` returned a *fraction* when the equity peak
went above zero and *absolute currency* when it never did, then compared both
against the same ``bar.max_drawdown``. Rin named the two branches with concrete
numbers — ``+500/-20/+50`` -> 0.0377 and ``-10/-10/-10`` -> 30.0 — which are not
commensurable, and which one you got depended on the sign of the ledger rather
than on any ratified decision.

These tests pin both branches and the mismatch refusal.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest
from cabal_gate.bar import BarRegistry, RatificationError, evaluate_evidence_against_bar
from cabal_gate.evidence import compile_evidence, compute_max_drawdown
from cabal_gate.types import BarStatus, BlockReason, DrawdownUnit, MetricStatus, Outcome

from tests.unit.cabal_gate.conftest import UTC, make_bar, make_trade


def _trades(pnls: list[float]):
    return [make_trade(is_win=p > 0, net_pnl=p, day=i + 1) for i, p in enumerate(pnls)]


# ---------------------------------------------------------------------------
# Branch 1: the peak goes positive -> fraction of peak
# ---------------------------------------------------------------------------


def test_positive_peak_branch_returns_a_fraction_of_peak():
    """Rin's worked example: +500/-20/+50 -> worst 20 against a 530 peak."""
    metric = compute_max_drawdown(
        _trades([500.0, -20.0, 50.0]), DrawdownUnit.FRACTION_OF_PEAK
    )
    assert metric.status is MetricStatus.OK
    assert metric.value == pytest.approx(20 / 530)


def test_the_fraction_branch_holds_across_growth_orders():
    """Order changes the peak, but never the *unit*.

    [500,-20,50] peaks at 530 and [500,50,-20] peaks at 550, so the fractions
    differ — both are nevertheless fractions of their own peak, and neither is
    the absolute magnitude 20.0 the slice-S1 fallback would have produced for
    one of them.
    """
    early = compute_max_drawdown(_trades([500.0, -20.0, 50.0]), DrawdownUnit.FRACTION_OF_PEAK)
    late = compute_max_drawdown(_trades([500.0, 50.0, -20.0]), DrawdownUnit.FRACTION_OF_PEAK)

    assert early.value == pytest.approx(20 / 530)
    assert late.value == pytest.approx(20 / 550)
    assert early.value < 1.0 and late.value < 1.0
    assert early.value != pytest.approx(20.0)


# ---------------------------------------------------------------------------
# Branch 2: the peak never goes positive -> UNCOMPUTABLE, never an absolute
# ---------------------------------------------------------------------------


def test_never_positive_peak_is_uncomputable_under_the_fraction_semantics():
    """Rin's second example: -10/-10/-10 must NOT silently become 30.0."""
    metric = compute_max_drawdown(_trades([-10.0, -10.0, -10.0]), DrawdownUnit.FRACTION_OF_PEAK)
    assert metric.status is MetricStatus.UNCOMPUTABLE
    assert metric.value is None


def test_never_positive_peak_yields_a_number_only_when_the_bar_names_that_unit():
    """Absolute currency is legal, but only because a bar said so."""
    metric = compute_max_drawdown(_trades([-10.0, -10.0, -10.0]), DrawdownUnit.ABSOLUTE_CURRENCY)
    assert metric.status is MetricStatus.OK
    assert metric.value == pytest.approx(30.0)


def test_absolute_currency_is_used_consistently_for_a_positive_peak_too():
    """One semantic per bar: no branch re-interprets the unit."""
    metric = compute_max_drawdown(_trades([500.0, -20.0, 50.0]), DrawdownUnit.ABSOLUTE_CURRENCY)
    assert metric.value == pytest.approx(20.0)
    assert metric.value != pytest.approx(20 / 530)


def test_a_never_losing_series_is_still_a_genuine_zero():
    winners = _trades([50.0, 50.0, 50.0])
    metric = compute_max_drawdown(winners, DrawdownUnit.FRACTION_OF_PEAK)
    assert metric.value == 0.0
    assert metric.status is MetricStatus.OK


def test_an_empty_series_is_empty_window_in_either_unit():
    for unit in DrawdownUnit:
        assert compute_max_drawdown([], unit).status is MetricStatus.EMPTY_WINDOW


# ---------------------------------------------------------------------------
# The evidence records which unit it used
# ---------------------------------------------------------------------------


def test_compiled_evidence_records_the_unit_it_was_compiled_in(signal, holdout_window, good_stats):
    evidence = compile_evidence(
        signal,
        _trades([100.0, -10.0]),
        good_stats,
        holdout_window,
        drawdown_unit=DrawdownUnit.ABSOLUTE_CURRENCY,
    )
    assert evidence.drawdown_unit is DrawdownUnit.ABSOLUTE_CURRENCY


def test_the_never_positive_ledger_fails_closed_end_to_end(signal, holdout_window, good_stats):
    """A never-positive ledger is evidence-incomplete, not a passing drawdown."""
    evidence = compile_evidence(
        signal, _trades([-10.0, -10.0, -10.0]), good_stats, holdout_window
    )
    assert evidence.max_drawdown.status is MetricStatus.UNCOMPUTABLE
    assert not evidence.is_complete


# ---------------------------------------------------------------------------
# Mismatch: the two sides must agree on the unit before anything is compared
# ---------------------------------------------------------------------------


def _active_bar(unit: DrawdownUnit, derived_window, temporal):
    return replace(
        make_bar(derived_window=derived_window, temporal=temporal, drawdown_unit=unit),
        status=BarStatus.ACTIVE,
        ratified_by="owner",
        ratified_at=datetime(2026, 10, 1, tzinfo=UTC),
    )


def test_a_bar_unit_mismatch_blocks(signal, holdout_window, good_stats, derived_window, bound_temporal, now):
    """Evidence in absolute currency cannot clear a fraction-of-peak bar."""
    bar = _active_bar(DrawdownUnit.FRACTION_OF_PEAK, derived_window, bound_temporal)
    evidence = compile_evidence(
        signal,
        _trades([100.0, -10.0]),
        good_stats,
        holdout_window,
        drawdown_unit=DrawdownUnit.ABSOLUTE_CURRENCY,
    )
    decision = evaluate_evidence_against_bar(evidence, bar, now=now)

    assert decision.outcome is Outcome.BLOCK
    assert decision.reason is BlockReason.DRAWDOWN_UNIT_MISMATCH
    assert "not commensurable" in decision.detail


def test_the_mismatch_check_is_symmetric(signal, holdout_window, good_stats, derived_window, bound_temporal, now):
    """The other direction must block too — the unit is not a bar-side-only check."""
    bar = _active_bar(DrawdownUnit.ABSOLUTE_CURRENCY, derived_window, bound_temporal)
    evidence = compile_evidence(
        signal,
        _trades([100.0, -10.0]),
        good_stats,
        holdout_window,
        drawdown_unit=DrawdownUnit.FRACTION_OF_PEAK,
    )
    decision = evaluate_evidence_against_bar(evidence, bar, now=now)
    assert decision.reason is BlockReason.DRAWDOWN_UNIT_MISMATCH


def test_a_matching_unit_evaluates_normally(signal, holdout_window, good_stats, derived_window, bound_temporal, now):
    bar = _active_bar(DrawdownUnit.FRACTION_OF_PEAK, derived_window, bound_temporal)
    evidence = compile_evidence(
        signal, _trades([500.0, -20.0, 50.0]), good_stats, holdout_window
    )
    decision = evaluate_evidence_against_bar(evidence, bar, now=now)
    assert decision.reason is not BlockReason.DRAWDOWN_UNIT_MISMATCH


# ---------------------------------------------------------------------------
# The unit is a ratified, named bar choice — never selected by a fallback
# ---------------------------------------------------------------------------


def test_a_bar_defaults_to_fraction_of_peak(bound_temporal):
    """The default is the spec's fraction semantics; nothing opts out silently."""
    assert make_bar(temporal=bound_temporal).drawdown_unit is DrawdownUnit.FRACTION_OF_PEAK


def test_an_absolute_currency_bar_is_ratifiable_only_when_explicitly_named(bound_temporal):
    """Naming the unit is a Owner decision; the registry records it like any other."""
    from cabal_gate.bar import BarRegistry

    registry = BarRegistry()
    registry.add(
        replace(
            make_bar(version="bar-abs", temporal=bound_temporal),
            drawdown_unit=DrawdownUnit.ABSOLUTE_CURRENCY,
        )
    )
    promoted = registry.ratify(
        "bar-abs", ratified_by="owner", ratified_at=datetime(2026, 10, 1, tzinfo=UTC)
    )
    assert promoted.drawdown_unit is DrawdownUnit.ABSOLUTE_CURRENCY
    assert registry.active_bar().drawdown_unit is DrawdownUnit.ABSOLUTE_CURRENCY


def test_registry_restore_preserves_the_declared_unit(derived_window, bound_temporal):
    bar = replace(
        make_bar(derived_window=derived_window, temporal=bound_temporal),
        drawdown_unit=DrawdownUnit.ABSOLUTE_CURRENCY,
        status=BarStatus.ACTIVE,
        ratified_by="owner",
        ratified_at=datetime(2026, 10, 1, tzinfo=UTC),
    )
    registry = BarRegistry()
    assert registry.restore(bar).drawdown_unit is DrawdownUnit.ABSOLUTE_CURRENCY


def test_restore_still_refuses_an_unratified_active_bar(bound_temporal):
    registry = BarRegistry()
    with pytest.raises(RatificationError):
        registry.restore(
            replace(make_bar(temporal=bound_temporal), status=BarStatus.ACTIVE)
        )
