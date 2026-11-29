"""evaluation.py — dry-run evaluation pipeline.

Wires the pieces in the only order the spec permits: **liveness (GATE-3) and
degraded state (GATE-8) first**, then compile evidence (GATE-1), assert the
holdout, evaluate against the ACTIVE ratified bar (GATE-2), and finally build
the one-screen case (GATE-5 / NFR-1).

Slice S2's ordering rule is deliberate. A dead or muted evidence pipeline has
no business producing a numeric comparison at all: if the heartbeat source is
absent there is nothing to measure, and if the extension factors are neutral
the numbers that came out are not evidence about the strategy. Both are
decided before the bar is consulted, so neither can be "overlooked" by a caller
that only wanted the bar verdict.

**This pipeline emits recommendations only.** There is no live arming path here
and no code path that writes an authorization. Reaching real money requires the
GATE-10 consumer contract, Owner's recorded sign-off, and an unexpired gate
record — all of which live in later slices. A ``PASS`` from this module means
"the paper bar is met and this signal is eligible for the next stage", nothing
more.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from .bar import BarRegistry, evaluate_evidence_against_bar
from .case import CaseContractError, build_case
from .degraded import DegradedReport, evaluate_degraded_state, mark_rederivation_required
from .evidence import HoldoutViolation, assert_holdout_disjoint, compile_evidence
from .liveness import HeartbeatReading, evaluate_liveness
from .types import (
    BarVersion,
    BlockReason,
    DrawdownUnit,
    EvidenceSet,
    EvidenceWindow,
    GateCase,
    GateDecision,
    Metric,
    Outcome,
    SignalRef,
    SignalStats,
    Trade,
)


@dataclass(frozen=True)
class EvaluationResult:
    """The complete dry-run outcome for one signal."""

    signal: SignalRef
    evidence: EvidenceSet
    decision: GateDecision
    case: GateCase | None
    holdout_violation: str | None = None
    #: GATE-3: set when liveness produced a blocking decision (absent or stale).
    liveness_decision: GateDecision | None = None
    #: GATE-8: set when degraded-engine state produced a blocking decision.
    degraded_decision: GateDecision | None = None


class DryRunEvaluator:
    """Read-only evaluator over an in-memory evidence projection.

    ``signals`` is a read-only mapping of signal identity to the trades and stats
    block published for it. The evaluator never writes to any of it (NFR-2).
    """

    def __init__(
        self,
        registry: BarRegistry,
        *,
        signals: dict[SignalRef, tuple[list[Trade], SignalStats | None]] | None = None,
    ) -> None:
        self._registry = registry
        self._signals = signals or {}

    def register_signal(
        self,
        signal: SignalRef,
        trades: Iterable[Trade],
        stats: SignalStats | None,
    ) -> None:
        self._signals[signal] = (list(trades), stats)

    def evaluate_signal(
        self,
        signal: SignalRef,
        *,
        window: EvidenceWindow,
        now: datetime,
        candidates_considered: int = 1,
        build_case_artifact: bool = True,
        degraded: DegradedReport | None = None,
        heartbeat: HeartbeatReading | None = None,
        concurrency_disclosure: str = "unknown (dry-run)",
        proxy_fix_landed: bool = False,
    ) -> EvaluationResult:
        """Run the full dry-run pipeline for one signal."""
        trades, stats = self._signals.get(signal, ([], None))
        bar = self._registry.active_bar()

        # -- GATE-3: liveness before measurement -----------------------------
        # A pipeline with no heartbeat (or a stale one) is refused outright.
        # Passing ``heartbeat=None`` means "no reading was taken at all", which
        # is distinct from a reading that came back ABSENT; a caller that wants
        # the absent case must pass a real absent reading.
        if heartbeat is not None:
            bound = None if bar is None else bar.temporal.heartbeat_bound_seconds
            liveness_decision = evaluate_liveness(heartbeat, bound_seconds=bound, signal=signal)
            if liveness_decision is not None:
                return EvaluationResult(
                    signal=signal,
                    evidence=_unmeasured(window, signal, bar),
                    decision=liveness_decision,
                    case=None,
                    liveness_decision=liveness_decision,
                )

        # -- GATE-8: degraded-engine state before any bar comparison ---------
        report = degraded if degraded is not None else DegradedReport()
        if bar is not None:
            effective_bar = mark_rederivation_required(bar, proxy_fix_landed=proxy_fix_landed)
            degraded_decision = evaluate_degraded_state(
                effective_bar,
                report,
                signal=signal,
                proxy_fix_landed=proxy_fix_landed,
            )
            if degraded_decision is not None:
                return EvaluationResult(
                    signal=signal,
                    evidence=_unmeasured(window, signal, effective_bar),
                    decision=degraded_decision,
                    case=None,
                    degraded_decision=degraded_decision,
                )
            bar = effective_bar

        unit = DrawdownUnit.FRACTION_OF_PEAK if bar is None else bar.drawdown_unit
        evidence = compile_evidence(
            signal=signal,
            trades=trades,
            stats=stats,
            window=window,
            candidates_considered=candidates_considered,
            drawdown_unit=unit,
        )

        # Holdout is asserted whenever there is a bar to be disjoint from. A
        # violation is itself a block: evaluating a bar in-sample is not a pass.
        holdout_violation = None
        if bar is not None:
            try:
                assert_holdout_disjoint(window, bar.derived_window)
            except HoldoutViolation as exc:
                holdout_violation = str(exc)

        if holdout_violation is not None:
            decision = GateDecision(
                signal=signal,
                outcome=Outcome.BLOCK,
                reason=BlockReason.EVIDENCE_STALE,
                detail=holdout_violation,
                bar_version=bar.version if bar else None,
                recommendation="holdout violated; evaluation window overlaps the derivation window",
            )
        else:
            decision = evaluate_evidence_against_bar(evidence, bar, now=now)

        case = None
        if build_case_artifact and bar is not None and decision.reason is not BlockReason.BAR_UNRATIFIED:
            try:
                case = build_case(
                    evidence,
                    decision,
                    bar,
                    stats,
                    now=now,
                    degraded_factors=report.case_factors(),
                    concurrency_disclosure=concurrency_disclosure,
                )
            except CaseContractError:
                # A contract violation must not silently produce a case that
                # looks decision-ready. Leave case=None; the decision stands.
                case = None

        return EvaluationResult(
            signal=signal,
            evidence=evidence,
            decision=decision,
            case=case,
            holdout_violation=holdout_violation,
        )


def _unmeasured(
    window: EvidenceWindow,
    signal: SignalRef,
    bar: BarVersion | None,
) -> EvidenceSet:
    """A well-formed evidence set for a signal refused *before* measurement.

    Every metric is EMPTY_WINDOW, which is the honest description of "we did
    not measure this" — never a zero that could be mistaken for a
    measurement.
    """
    unit = DrawdownUnit.FRACTION_OF_PEAK if bar is None else bar.drawdown_unit
    return EvidenceSet(
        signal=signal,
        window=window,
        trade_count=Metric.empty_window("trade_count"),
        win_rate=Metric.empty_window("win_rate"),
        max_drawdown=Metric.empty_window("max_drawdown"),
        drawdown_unit=unit,
    )


__all__ = ["DryRunEvaluator", "EvaluationResult"]
