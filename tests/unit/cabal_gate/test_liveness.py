"""GATE-3 liveness acceptance checks (spec §9): stale -> BLOCK, absent -> BLOCK.

The spec's hostile fixtures here are *absent heartbeat source* and a pipeline
that is dead in a way the case cannot see. Both must BLOCK, and neither may
arrive as ``None``, ``0``, or "unknown, assume fresh".
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import timedelta

import pytest
from cabal_gate.bar import BarRegistry
from cabal_gate.evaluation import DryRunEvaluator
from cabal_gate.liveness import (
    HeartbeatReading,
    HeartbeatSource,
    evaluate_liveness,
    read_cron_health,
    read_ledger_mtime,
)
from cabal_gate.types import BarStatus, BlockReason, MetricStatus, Outcome

from tests.unit.cabal_gate.conftest import make_bar

# ---------------------------------------------------------------------------
# Stale heartbeat -> BLOCK
# ---------------------------------------------------------------------------


def test_a_stale_heartbeat_blocks_as_stale_evidence(signal, now):
    reading = HeartbeatReading(
        source=HeartbeatSource.LEDGER_MTIME,
        age_seconds=3600.0,
        observed_at=now,
        detail="ledger mtime",
    )
    decision = evaluate_liveness(reading, bound_seconds=300, signal=signal)

    assert decision is not None
    assert decision.outcome is Outcome.BLOCK
    assert decision.reason is BlockReason.EVIDENCE_STALE
    assert "exceeds the ratified bound" in decision.detail


def test_a_fresh_heartbeat_within_the_bound_does_not_block(signal, now):
    reading = HeartbeatReading(
        source=HeartbeatSource.CRON_HEALTH,
        age_seconds=45.0,
        observed_at=now,
        detail="last success",
    )
    assert evaluate_liveness(reading, bound_seconds=300, signal=signal) is None


def test_the_bound_is_exactly_inclusive(signal, now):
    """At the bound the heartbeat is still fresh; one second past it is not."""
    reading = HeartbeatReading(
        source=HeartbeatSource.CRON_HEALTH, age_seconds=300.0, observed_at=now, detail="edge"
    )
    assert evaluate_liveness(reading, bound_seconds=300, signal=signal) is None

    over = replace(reading, age_seconds=301.0)
    assert evaluate_liveness(over, bound_seconds=300, signal=signal) is not None


# ---------------------------------------------------------------------------
# Absent heartbeat source -> BLOCK, never undefined (spec §3 GATE-3)
# ---------------------------------------------------------------------------


def test_absent_heartbeat_source_blocks_distinctly_from_stale(signal, now):
    reading = HeartbeatReading(
        source=HeartbeatSource.ABSENT,
        age_seconds=None,
        observed_at=now,
        detail="no health record",
    )
    decision = evaluate_liveness(reading, bound_seconds=300, signal=signal)

    assert decision is not None
    assert decision.outcome is Outcome.BLOCK
    # Distinct reason: 'absent' must never be reported as 'stale'.
    assert decision.reason is BlockReason.HEARTBEAT_ABSENT
    assert decision.reason is not BlockReason.EVIDENCE_STALE


def test_absent_beats_stale_in_the_check_order(signal, now):
    """An absent source is not compared against the bound at all."""
    absent = HeartbeatReading(
        source=HeartbeatSource.ABSENT, age_seconds=None, observed_at=now, detail="gone"
    )
    decision = evaluate_liveness(absent, bound_seconds=1, signal=signal)
    assert decision is not None
    assert decision.reason is BlockReason.HEARTBEAT_ABSENT


def test_a_missing_ledger_file_is_an_absent_source(tmp_path, now):
    reading = read_ledger_mtime(tmp_path / "does-not-exist.ledger", now=now)
    assert reading.source is HeartbeatSource.ABSENT
    assert reading.is_absent
    assert reading.age_seconds is None


def test_an_empty_cron_health_history_is_an_absent_source(now):
    """The 'no health record' half of GATE-3's absent clause."""
    reading = read_cron_health([], now=now)
    assert reading.source is HeartbeatSource.ABSENT
    assert reading.is_absent


def test_a_present_ledger_file_reports_its_age(tmp_path, now):
    ledger = tmp_path / "paper.ledger"
    ledger.write_text("{}\n")
    # Pin mtime to exactly 60s before `now` so the age is deterministic.
    stamp = now.timestamp() - 60
    os.utime(ledger, (stamp, stamp))

    reading = read_ledger_mtime(ledger, now=now)
    assert reading.source is HeartbeatSource.LEDGER_MTIME
    assert reading.is_alive
    assert reading.age_seconds == pytest.approx(60, abs=1)


def test_a_future_dated_heartbeat_is_refused_not_trusted(tmp_path, now):
    """Clock skew must not be reported as a perfectly fresh pipeline."""
    ledger = tmp_path / "paper.ledger"
    ledger.write_text("{}\n")
    stamp = now.timestamp() + 600
    os.utime(ledger, (stamp, stamp))

    reading = read_ledger_mtime(ledger, now=now)
    assert reading.is_absent


def test_cron_health_uses_the_most_recent_success(now):
    stale = now - timedelta(seconds=900)
    recent = now - timedelta(seconds=30)
    reading = read_cron_health([stale, recent], now=now)
    assert reading.source is HeartbeatSource.CRON_HEALTH
    assert reading.age_seconds == pytest.approx(30)


# ---------------------------------------------------------------------------
# NFR-3: an unbound bound fails closed rather than skipping the check
# ---------------------------------------------------------------------------


def test_an_unbound_heartbeat_bound_blocks_rather_than_skipping(signal, now):
    reading = HeartbeatReading(
        source=HeartbeatSource.CRON_HEALTH, age_seconds=1.0, observed_at=now, detail="fresh"
    )
    decision = evaluate_liveness(reading, bound_seconds=None, signal=signal)

    assert decision is not None
    assert decision.outcome is Outcome.BLOCK
    assert decision.reason is BlockReason.BAR_INCOMPLETE
    assert "NFR-3" in decision.detail


# ---------------------------------------------------------------------------
# Evaluator integration: liveness is decided BEFORE measurement
# ---------------------------------------------------------------------------


def _evaluator(derived_window, bound_temporal, now):
    """An evaluator with one ratified, fully bound ACTIVE bar."""
    registry = BarRegistry()
    bar = replace(
        make_bar(derived_window=derived_window, temporal=bound_temporal),
        status=BarStatus.ACTIVE,
        ratified_by="owner",
        ratified_at=now,
    )
    registry.restore(bar)
    return DryRunEvaluator(registry)


def test_the_evaluator_blocks_an_absent_heartbeat_before_compiling_evidence(
    signal, holdout_window, ledger_trades, good_stats, derived_window, bound_temporal, now
):
    evaluator = _evaluator(derived_window, bound_temporal, now)
    evaluator.register_signal(signal, ledger_trades, good_stats)

    absent = HeartbeatReading(
        source=HeartbeatSource.ABSENT, age_seconds=None, observed_at=now, detail="no file"
    )
    result = evaluator.evaluate_signal(
        signal, window=holdout_window, now=now, heartbeat=absent
    )

    assert result.decision.outcome is Outcome.BLOCK
    assert result.decision.reason is BlockReason.HEARTBEAT_ABSENT
    assert result.liveness_decision is not None
    # Nothing was measured: every metric is empty-window, not a zero.
    assert result.evidence.trade_count.status is MetricStatus.EMPTY_WINDOW
    assert result.case is None


def test_the_evaluator_blocks_a_stale_heartbeat(
    signal, holdout_window, ledger_trades, good_stats, derived_window, bound_temporal, now
):
    evaluator = _evaluator(derived_window, bound_temporal, now)
    evaluator.register_signal(signal, ledger_trades, good_stats)

    stale = HeartbeatReading(
        source=HeartbeatSource.CRON_HEALTH, age_seconds=99_999.0, observed_at=now, detail="dead"
    )
    result = evaluator.evaluate_signal(signal, window=holdout_window, now=now, heartbeat=stale)

    assert result.decision.outcome is Outcome.BLOCK
    assert result.decision.reason is BlockReason.EVIDENCE_STALE


def test_a_healthy_heartbeat_lets_the_normal_pipeline_run(
    signal, holdout_window, ledger_trades, good_stats, derived_window, bound_temporal, now
):
    evaluator = _evaluator(derived_window, bound_temporal, now)
    evaluator.register_signal(signal, ledger_trades, good_stats)

    healthy = HeartbeatReading(
        source=HeartbeatSource.CRON_HEALTH, age_seconds=5.0, observed_at=now, detail="live"
    )
    result = evaluator.evaluate_signal(signal, window=holdout_window, now=now, heartbeat=healthy)

    assert result.liveness_decision is None
    assert result.decision.outcome is Outcome.PASS
    assert result.evidence.trade_count.value == pytest.approx(10)
