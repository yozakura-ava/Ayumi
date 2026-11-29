"""case.py — GATE-5 one-screen case builder + NFR-1 legibility bound.

The case is the artifact a human actually reads to decide whether a signal may
approach real money. It therefore has a mechanical legibility contract (NFR-1):
**one artifact, at most 25 rendered lines, at most 20 fields, all GATE-5 fields
present.** Those bounds are asserted in ``tests/unit/cabal_gate/test_case.py``.

GATE-5's required content is: evidence numbers versus the bar, temporal
validity, risk flags (including the degraded-engine flag and the live-signal
concurrency disclosure), and the recommendation. Missing any of them is a
contract violation, not a style issue — hence :func:`build_case` refuses to
produce a case whose fields do not line up.
"""

from __future__ import annotations

from dataclasses import fields
from datetime import datetime

from .types import (
    REQUIRED_CASE_FIELDS,
    BarVersion,
    EvidenceSet,
    GateCase,
    GateDecision,
    Outcome,
    SignalStats,
    WindowPair,
)

#: NFR-1 mechanical bounds.
MAX_RENDERED_LINES = 25
MAX_FIELDS = 20


class CaseContractError(ValueError):
    """The built case violates NFR-1 (line/field budget or missing GATE-5 field)."""


def build_case(
    evidence: EvidenceSet,
    decision: GateDecision,
    bar: BarVersion | None,
    stats: SignalStats | None,
    *,
    now: datetime,
    degraded_factors: tuple[str, ...] | None = None,
    concurrency_disclosure: str = "unknown (dry-run)",
) -> GateCase:
    """Assemble the GATE-5 case and enforce NFR-1 before returning it.

    ``degraded_factors`` and ``concurrency_disclosure`` are inputs rather than
    lookups: the gate has no engine-health or portfolio wiring, and inventing
    those values here would be reporting a measurement the gate did not make.

    GATE-8 shapes the first one: ``None`` means the engine is healthy, a
    non-empty tuple means degraded *and names the silent factors*, and an empty
    tuple is refused by :func:`assert_case_contract` because "degraded" without
    a named factor is exactly the unusable flag this replaces.
    """
    if bar is None:
        raise CaseContractError("cannot build a case without an active bar version")

    expires_at = bar.expires_at()
    evidence_age = evidence.window.age_at(now).total_seconds()

    case = GateCase(
        signal=evidence.signal,
        outcome=decision.outcome,
        reason=decision.reason,
        trade_count=evidence.trade_count,
        win_rate=evidence.win_rate,
        max_drawdown=evidence.max_drawdown,
        bar_version=bar.version,
        bar_min_trade_count=bar.min_trade_count,
        bar_required_win_rate=bar.required_win_rate(evidence.candidates_considered),
        bar_max_drawdown=bar.max_drawdown,
        bar_drawdown_unit=bar.drawdown_unit,
        best_of_n=evidence.candidates_considered,
        windows=WindowPair(evaluated=evidence.window, derived=bar.derived_window),
        evidence_age_seconds=evidence_age,
        bar_expires_in_seconds=None if expires_at is None else (expires_at - now).total_seconds(),
        heartbeat_age_seconds=None if stats is None else stats.heartbeat_age_seconds,
        degraded_factors=degraded_factors,
        concurrency_disclosure=concurrency_disclosure,
        recommendation=decision.recommendation or decision.detail,
        assessed_at=now,
    )

    assert_case_contract(case)
    return case


def assert_case_contract(case: GateCase) -> None:
    """Mechanically verify NFR-1 and GATE-5 field completeness."""
    present = {f.name for f in fields(case)}
    missing = [name for name in REQUIRED_CASE_FIELDS if name not in present]
    if missing:
        raise CaseContractError(f"case is missing required GATE-5 fields: {', '.join(missing)}")

    field_count = len(present)
    if field_count > MAX_FIELDS:
        raise CaseContractError(f"case has {field_count} fields, budget is {MAX_FIELDS} (NFR-1)")

    line_count = case.rendered_line_count
    if line_count > MAX_RENDERED_LINES:
        raise CaseContractError(f"case renders {line_count} lines, budget is {MAX_RENDERED_LINES} (NFR-1)")

    if case.outcome not in tuple(Outcome):
        raise CaseContractError(f"case carries an unknown outcome: {case.outcome!r}")

    # GATE-8: a case may flag degradation, but it may never flag it without
    # naming the silent factors.
    if case.degraded_factors is not None and not case.degraded_factors:
        raise CaseContractError(
            "case is marked degraded but names no silent factors (GATE-8)"
        )


__all__ = [
    "CaseContractError",
    "MAX_FIELDS",
    "MAX_RENDERED_LINES",
    "REQUIRED_CASE_FIELDS",
    "assert_case_contract",
    "build_case",
]
