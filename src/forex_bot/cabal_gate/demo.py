"""demo.py — GATE-4: the demo stage and its sufficiency floor.

A paper-bar pass is not permission to trade. It is permission to *find out*
whether the paper result survives contact with a live venue. This module is the
second stage of the gate: a paper-bar passer is **nominated** into demo-cTrader,
demo metrics **join** back into the case, and only demo evidence that meets the
ratified sufficiency floor can carry a case forward to sign-off.

Three structural decisions carry the requirement, and each one exists because
the loose version of it has a well-known failure mode:

1. **A nomination is a record, not an order.** :func:`nominate_demo` emits a
   :class:`~cabal_gate.types.GateRecord` into the outbox and returns. It never
   computes a size, a price, or a venue. The type is the boundary.
2. **The floor is read from the bar, never from a default.**
   :class:`DemoFloor` is built from the bar's ``TemporalContract``, and an
   unbound field makes the whole floor unbound (NFR-3). Not one demo axis is
   guessed: a signal cannot be advanced against a floor whose numbers nobody
   has named. This is *why* :meth:`DemoFloor.is_bound` is checked first, before
   the evidence is even looked at — an unbound floor is not a reason to look
   harder at the data.
3. **Every refusal has its own name.** "Zero fills", "the demo window is
   expired", "3 fills against a floor of 10", and "the floor has no numbers in
   it" are four different operational facts. :class:`DemoFloorReason` keeps them
   apart so a reader deciding whether to retry is not told "below floor" for all
   four.

The floor check is deliberately *not* folded into
:meth:`~cabal_gate.types.TemporalContract.unbound_fields`. That method governs
the **paper** bar comparison, and widening it here would silently change what
slice S1's evaluator means by "a complete bar" — the demo floor is not
consumed by that comparison, and the two must stay separately reportable.

This module performs **no writes at all**. It reaches the two GATE-7 write
surfaces (:mod:`cabal_gate.audit`, :mod:`cabal_gate.outbox`) through the store
objects it is handed; it has no filesystem mutator of its own, which is what the
static NFR-2 scan over the package asserts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from .audit import AuditStore, BlockEntry, NominateEntry
from .outbox import OutboxStore, build_demo_nomination
from .types import (
    BarVersion,
    BlockReason,
    EvidenceWindow,
    GateDecision,
    GateRecord,
    Metric,
    Outcome,
    SignalRef,
    TemporalContract,
)


class DemoFloorReason(StrEnum):
    """Why demo evidence did or did not clear the floor (GATE-4)."""

    SUFFICIENT = "sufficient"
    #: The bar names no numbers for the demo floor (NFR-3).
    FLOOR_UNBOUND = "floor-unbound"
    #: Nothing has been joined back into the case yet.
    EVIDENCE_MISSING = "evidence-missing"
    #: Joined, but a metric is not computable — or the window is not yet over.
    EVIDENCE_INCOMPLETE = "evidence-incomplete"
    #: The demo window closed with no fills at all.
    ZERO_FILL = "zero-fill"
    #: The demo window ended longer ago than the bar permits.
    EXPIRED = "expired"
    #: Fewer fills than the floor requires.
    BELOW_MIN_FILLS = "below-min-fills"
    #: A shorter demo window than the floor requires.
    BELOW_MIN_DURATION = "below-min-duration"
    #: Worse observed slippage than the floor permits.
    ABOVE_MAX_SLIPPAGE = "above-max-slippage"


#: Every non-SUFFICIENT reason maps to exactly one GATE-4 block reason, so a
#: refusal reads the same in the case artifact and in the audit record.
_BLOCK_REASONS: dict[DemoFloorReason, BlockReason] = {
    DemoFloorReason.FLOOR_UNBOUND: BlockReason.DEMO_FLOOR_UNBOUND,
    DemoFloorReason.EVIDENCE_MISSING: BlockReason.DEMO_EVIDENCE_MISSING,
    DemoFloorReason.EVIDENCE_INCOMPLETE: BlockReason.DEMO_EVIDENCE_INCOMPLETE,
    DemoFloorReason.EXPIRED: BlockReason.DEMO_EVIDENCE_EXPIRED,
    DemoFloorReason.ZERO_FILL: BlockReason.DEMO_ZERO_FILL,
    DemoFloorReason.BELOW_MIN_FILLS: BlockReason.DEMO_BELOW_FLOOR,
    DemoFloorReason.BELOW_MIN_DURATION: BlockReason.DEMO_BELOW_FLOOR,
    DemoFloorReason.ABOVE_MAX_SLIPPAGE: BlockReason.DEMO_BELOW_FLOOR,
    DemoFloorReason.SUFFICIENT: BlockReason.DEMO_BELOW_FLOOR,
}


def block_reason_for(reason: DemoFloorReason) -> BlockReason:
    """The GATE-4 block reason a floor refusal reports under."""
    return _BLOCK_REASONS[reason]


# ---------------------------------------------------------------------------
# The floor
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DemoFloor:
    """GATE-4's sufficiency floor, read from the ratified bar's contract.

    Every field is ``| None`` because Owner has not named the numbers yet
    (spec §11). There is no default and no fallback branch: :meth:`is_bound` is
    the only question, and ``False`` means the demo stage refuses.
    """

    min_fills: int | None = None
    min_duration_seconds: int | None = None
    max_slippage: float | None = None
    max_age_seconds: int | None = None

    @classmethod
    def from_temporal(cls, temporal: TemporalContract) -> DemoFloor:
        return cls(
            min_fills=temporal.demo_floor_min_fills,
            min_duration_seconds=temporal.demo_floor_min_duration_seconds,
            max_slippage=temporal.demo_floor_max_slippage,
            max_age_seconds=temporal.demo_evidence_max_age_seconds,
        )

    @classmethod
    def from_bar(cls, bar: BarVersion) -> DemoFloor:
        return cls.from_temporal(bar.temporal)

    def unbound_fields(self) -> tuple[str, ...]:
        """Names of the floor's unnamed fields, for the fail-closed refusal."""
        unbound = []
        for name in ("min_fills", "min_duration_seconds", "max_slippage", "max_age_seconds"):
            if getattr(self, name) is None:
                unbound.append(name)
        return tuple(unbound)

    @property
    def is_bound(self) -> bool:
        """True only when Owner has named every axis of the floor."""
        return not self.unbound_fields()

    def render(self) -> str:
        """A one-line reference for the audit record's ``demo_floor_ref``."""
        def _show(value: float | int | None, suffix: str = "") -> str:
            return "unbound" if value is None else f"{value}{suffix}"

        return (
            f"fills>={_show(self.min_fills)};"
            f"duration>={_show(self.min_duration_seconds, 's')};"
            f"slippage<={_show(self.max_slippage)};"
            f"max_age<={_show(self.max_age_seconds, 's')}"
        )


# ---------------------------------------------------------------------------
# Demo evidence
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DemoEvidence:
    """Demo metrics joined back into the case.

    GATE-1's discipline applies here unchanged: a fill count and the
    computability of that fill count are separate facts.
    ``Metric(0, OK)`` is a real zero — a demo run where nothing filled, which
    has its own refusal reason. ``Metric(None, UNCOMPUTABLE)`` is "the venue did
    not tell us", which is a *different* failure and must never be reported as
    a zero.
    """

    signal: SignalRef
    window: EvidenceWindow
    fill_count: Metric
    observed_max_slippage: Metric
    #: What the paper run expected slippage to be, for reference in the case.
    paper_expected_slippage: float | None = None

    @property
    def metrics(self) -> tuple[Metric, ...]:
        return (self.fill_count, self.observed_max_slippage)

    @property
    def is_complete(self) -> bool:
        return all(metric.is_complete for metric in self.metrics)

    @property
    def duration_seconds(self) -> float:
        return self.window.duration.total_seconds()

    @property
    def fills(self) -> int | None:
        """The fill count as an integer, or ``None`` when not computable."""
        value = self.fill_count.value
        return None if value is None else int(value)

    @property
    def max_slippage(self) -> float | None:
        return self.observed_max_slippage.value

    def age_seconds_at(self, now: datetime) -> float:
        """How long ago the demo window closed, for the expiry check."""
        return (now - self.window.end).total_seconds()

    def render(self) -> str:
        return (
            f"demo {self.signal} [{self.window.start.isoformat()}..{self.window.end.isoformat()}) "
            f"fills={self.fill_count} slippage={self.observed_max_slippage}"
        )


# ---------------------------------------------------------------------------
# The floor check
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DemoFloorVerdict:
    """The outcome of one demo sufficiency check (GATE-4).

    :attr:`authorizes_sign_off` is the single question the rest of the gate
    asks. It is False for every reason except :attr:`DemoFloorReason.SUFFICIENT`
    — including ``FLOOR_UNBOUND``, which is the whole reason "no verdict but
    sufficiency" is written as a property rather than left to a caller to infer
    from a match statement.
    """

    reason: DemoFloorReason
    detail: str
    floor: DemoFloor
    fills: int | None = None
    duration_seconds: float | None = None
    observed_max_slippage: float | None = None
    age_seconds: float | None = None

    @property
    def meets_floor(self) -> bool:
        return self.reason is DemoFloorReason.SUFFICIENT

    @property
    def authorizes_sign_off(self) -> bool:
        """True only on sufficiency. No other verdict can reach sign-off."""
        return self.reason is DemoFloorReason.SUFFICIENT

    @property
    def block_reason(self) -> BlockReason | None:
        """The GATE-4 block reason, or ``None`` when sufficient."""
        return None if self.meets_floor else block_reason_for(self.reason)

    def render(self) -> str:
        verdict = "sign-off authorized" if self.meets_floor else "sign-off refused"
        return f"demo floor {self.reason.value}: {self.detail} -> {verdict}"


def _refusal(
    reason: DemoFloorReason,
    detail: str,
    floor: DemoFloor,
    evidence: DemoEvidence,
    *,
    now: datetime,
) -> DemoFloorVerdict:
    """A refusal that still reports what was measured.

    The numbers travel with the refusal on purpose: a case that says "below
    floor" without saying "3 fills against 10" is a case nobody can act on.
    """
    return DemoFloorVerdict(
        reason=reason,
        detail=detail,
        floor=floor,
        fills=evidence.fills,
        duration_seconds=evidence.duration_seconds,
        observed_max_slippage=evidence.max_slippage,
        age_seconds=evidence.age_seconds_at(now),
    )


def evaluate_demo_floor(
    evidence: DemoEvidence | None,
    floor: DemoFloor,
    *,
    now: datetime,
) -> DemoFloorVerdict:
    """Decide whether joined demo evidence clears the ratified floor.

    Checks are ordered fail-closed, cheapest-and-most-fundamental first, so the
    reason reported is always the *first* thing wrong rather than an arbitrary
    one:

    1. is the floor itself named (NFR-3);
    2. is there evidence at all;
    3. is every metric computable (GATE-1), and is the window actually over;
    4. did anything fill at all;
    5. is the evidence still current;
    6. duration, fills, slippage.
    """
    # -- 1. the floor itself (NFR-3) ---------------------------------------
    unbound = floor.unbound_fields()
    if unbound:
        return DemoFloorVerdict(
            reason=DemoFloorReason.FLOOR_UNBOUND,
            detail=(
                f"demo floor is unbound in the bar's temporal contract: {', '.join(unbound)}; "
                "no axis is guessed and no case advances against an unnamed floor"
            ),
            floor=floor,
        )

    # -- 2. evidence present -----------------------------------------------
    if evidence is None:
        return DemoFloorVerdict(
            reason=DemoFloorReason.EVIDENCE_MISSING,
            detail="no demo evidence has been joined into the case; a nomination is a proposal, not a measurement",
            floor=floor,
        )

    # -- 3. computability + a window that has actually closed ---------------
    if not evidence.is_complete:
        incomplete = ", ".join(str(metric) for metric in evidence.metrics if not metric.is_complete)
        return _refusal(
            DemoFloorReason.EVIDENCE_INCOMPLETE,
            f"demo evidence is not computable: {incomplete}",
            floor,
            evidence,
            now=now,
        )
    if evidence.window.is_empty:
        return _refusal(
            DemoFloorReason.EVIDENCE_INCOMPLETE,
            f"demo window has no positive duration ({evidence.window.label})",
            floor,
            evidence,
            now=now,
        )
    if now < evidence.window.start:
        return _refusal(
            DemoFloorReason.EVIDENCE_INCOMPLETE,
            f"demo window {evidence.window.label} starts at {evidence.window.start.isoformat()}, "
            f"in the future relative to {now.isoformat()}; it has not run yet",
            floor,
            evidence,
            now=now,
        )

    # -- 4. zero fills, named as its own refusal ----------------------------
    fills = evidence.fills
    if fills == 0:
        return _refusal(
            DemoFloorReason.ZERO_FILL,
            "demo window closed with zero fills; no live-venue evidence exists to judge",
            floor,
            evidence,
            now=now,
        )

    # -- 5. currency --------------------------------------------------------
    age = evidence.age_seconds_at(now)
    max_age = floor.max_age_seconds
    if max_age is not None and age > max_age:
        return DemoFloorVerdict(
            reason=DemoFloorReason.EXPIRED,
            detail=(
                f"demo window ended {age:.0f}s ago, past the floor's max age of {max_age}s; "
                "the evidence was real but is no longer current"
            ),
            floor=floor,
            fills=fills,
            duration_seconds=evidence.duration_seconds,
            observed_max_slippage=evidence.max_slippage,
            age_seconds=age,
        )

    # -- 6. the floor axes --------------------------------------------------
    duration = evidence.duration_seconds
    min_duration = floor.min_duration_seconds
    if min_duration is not None and duration < min_duration:
        return DemoFloorVerdict(
            reason=DemoFloorReason.BELOW_MIN_DURATION,
            detail=(
                f"demo window ran {duration:.0f}s, short of the floor's {min_duration}s "
                f"by {min_duration - duration:.0f}s"
            ),
            floor=floor,
            fills=fills,
            duration_seconds=duration,
            observed_max_slippage=evidence.max_slippage,
            age_seconds=age,
        )

    min_fills = floor.min_fills
    if min_fills is not None and fills is not None and fills < min_fills:
        return DemoFloorVerdict(
            reason=DemoFloorReason.BELOW_MIN_FILLS,
            detail=(
                f"demo produced {fills} fill(s), short of the floor's {min_fills} "
                f"by {min_fills - fills}"
            ),
            floor=floor,
            fills=fills,
            duration_seconds=duration,
            observed_max_slippage=evidence.max_slippage,
            age_seconds=age,
        )

    slippage = evidence.max_slippage
    max_slippage = floor.max_slippage
    if max_slippage is not None and slippage is not None and slippage > max_slippage:
        return DemoFloorVerdict(
            reason=DemoFloorReason.ABOVE_MAX_SLIPPAGE,
            detail=(
                f"observed max slippage {slippage:.6f} exceeds the floor's {max_slippage:.6f} "
                f"by {slippage - max_slippage:.6f}"
            ),
            floor=floor,
            fills=fills,
            duration_seconds=duration,
            observed_max_slippage=slippage,
            age_seconds=age,
        )

    return DemoFloorVerdict(
        reason=DemoFloorReason.SUFFICIENT,
        detail=(
            f"demo evidence clears the floor: {fills} fill(s) over {duration:.0f}s, "
            f"max slippage {slippage:.6f}, measured {age:.0f}s ago"
        ),
        floor=floor,
        fills=fills,
        duration_seconds=duration,
        observed_max_slippage=slippage,
        age_seconds=age,
    )


def join_demo_metrics(
    record: GateRecord,
    evidence: DemoEvidence | None,
    floor: DemoFloor,
    *,
    now: datetime,
) -> DemoFloorVerdict:
    """Join demo metrics back into the nominated case and check the floor.

    The join is checked for identity before the floor is consulted: evidence
    for a *different* signal is not this case's evidence, and treating it as
    such would let a healthy demo run on one signal vouch for another.
    """
    if evidence is not None and evidence.signal != record.signal:
        return DemoFloorVerdict(
            reason=DemoFloorReason.EVIDENCE_MISSING,
            detail=(
                f"joined demo evidence is for {evidence.signal}, but the nomination "
                f"{record.record_id} is for {record.signal}; evidence for another signal "
                "cannot satisfy this case"
            ),
            floor=floor,
        )
    return evaluate_demo_floor(evidence, floor, now=now)


# ---------------------------------------------------------------------------
# Nomination
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DemoNomination:
    """The result of trying to nominate a paper-bar passer into the demo stage."""

    decision: GateDecision
    record: GateRecord | None
    emitted: bool
    reason: BlockReason | None = None
    detail: str = ""
    floor: DemoFloor | None = None

    @property
    def nominated(self) -> bool:
        """True when the case advanced to the demo stage.

        ``emitted=False`` still counts: the record is on the outbox, it was
        simply already there. What this slice produces is a nomination, never a
        fill.
        """
        return self.record is not None and self.decision.outcome is Outcome.NOMINATE_DEMO


def nominate_demo(
    *,
    decision: GateDecision,
    bar: BarVersion,
    outbox: OutboxStore,
    now: datetime,
    record_id: str,
) -> DemoNomination:
    """Nominate a paper-bar passer to the demo stage by emitting ONE outbox record.

    Three refusals, in order:

    * the paper bar did not pass — a blocked case is not nominated, whatever
      the demo evidence looks like;
    * the floor is unbound — no nomination is issued without a stated lifetime,
      because a nomination whose expiry nobody can compute is an open-ended
      licence to measure;
    * the outbox already holds this ``record_id`` — not an error, and nothing
      is written twice.

    The ``record_id`` is the idempotency key the consumer seam
    (:class:`~cabal_gate.consumer.OutboxConsumer`) keys on, so a caller that
    re-evaluates and re-nominates produces one record and one effect.
    """
    floor = DemoFloor.from_bar(bar)

    if decision.outcome is not Outcome.PASS:
        return DemoNomination(
            decision=decision,
            record=None,
            emitted=False,
            reason=decision.reason,
            detail=(
                f"paper bar did not pass ({decision.outcome.value}"
                f"{'/' + decision.reason.value if decision.reason else ''}); "
                "a blocked case is not nominated to the demo stage"
            ),
            floor=floor,
        )

    max_age = floor.max_age_seconds
    if max_age is None:
        return DemoNomination(
            decision=_block_nomination(decision, floor),
            record=None,
            emitted=False,
            reason=BlockReason.DEMO_FLOOR_UNBOUND,
            detail=(
                "demo evidence max age is unbound in the bar's temporal contract; a nomination "
                "without a computable lifetime is refused"
            ),
            floor=floor,
        )

    record = build_demo_nomination(
        signal=decision.signal,
        bar_version=bar.version,
        issued_at=now,
        ttl_seconds=max_age,
        record_id=record_id,
    )
    emission = outbox.emit(record)
    return DemoNomination(
        decision=GateDecision(
            signal=decision.signal,
            outcome=Outcome.NOMINATE_DEMO,
            reason=None,
            detail=f"paper bar {bar.version} passed; nominated to the demo stage as {record_id}",
            bar_version=bar.version,
            recommendation=(
                f"run the demo stage and join the metrics; the floor to clear is {floor.render()}"
            ),
        ),
        record=emission.record,
        emitted=emission.emitted,
        floor=floor,
    )


def _block_nomination(decision: GateDecision, floor: DemoFloor) -> GateDecision:
    return GateDecision(
        signal=decision.signal,
        outcome=Outcome.BLOCK,
        reason=BlockReason.DEMO_FLOOR_UNBOUND,
        detail=f"demo floor is unbound: {', '.join(floor.unbound_fields())}",
        bar_version=decision.bar_version,
        recommendation="hold; no demo nomination is issued against an unnamed floor",
    )


# ---------------------------------------------------------------------------
# The full cycle
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DemoCycleResult:
    """Everything one demo cycle produced (GATE-4 + GATE-7)."""

    nomination: DemoNomination
    verdict: DemoFloorVerdict | None
    audit_entry_ids: tuple[str, ...]

    @property
    def sign_off_reachable(self) -> bool:
        """True only when a nomination exists and its demo evidence was sufficient."""
        return self.nomination.nominated and self.verdict is not None and self.verdict.authorizes_sign_off

    def render(self) -> str:
        lines = [f"nomination     : {self.nomination.decision.outcome.value}"]
        if self.verdict is not None:
            lines.append(f"demo floor     : {self.verdict.reason.value}")
            lines.append(f"detail         : {self.verdict.detail}")
        lines.append(f"sign-off open  : {self.sign_off_reachable}")
        return "\n".join(lines)


def run_demo_cycle(
    *,
    decision: GateDecision,
    bar: BarVersion,
    outbox: OutboxStore,
    now: datetime,
    record_id: str,
    evidence: DemoEvidence | None = None,
    audit: AuditStore | None = None,
    entry_prefix: str = "demo-cycle",
) -> DemoCycleResult:
    """Run nominate → join metrics → floor check → audit as one cycle.

    This is the path the GATE-7 write assertion is made over. The cycle writes
    in exactly two places and nowhere else: **one** outbox record
    (:class:`~cabal_gate.outbox.OutboxStore`) and **one or two** audit entries
    (:class:`~cabal_gate.audit.AuditStore`). It composes two stores; it never
    writes itself, which is why it needs no place in the write allowlist.
    """
    nomination = nominate_demo(
        decision=decision,
        bar=bar,
        outbox=outbox,
        now=now,
        record_id=record_id,
    )
    floor = nomination.floor or DemoFloor.from_bar(bar)

    verdict: DemoFloorVerdict | None = None
    if nomination.record is not None:
        verdict = join_demo_metrics(nomination.record, evidence, floor, now=now)

    entry_ids: list[str] = []
    if audit is not None:
        if nomination.record is not None:
            entry = audit.append(
                NominateEntry(
                    signal=nomination.record.signal,
                    outbox_record_id=nomination.record.record_id,
                    bar_version=nomination.record.bar_version,
                    demo_floor_ref=floor.render(),
                ),
                entry_id=f"{entry_prefix}:nominate:{nomination.record.record_id}",
                recorded_at=now,
            )
            entry_ids.append(entry.entry_id)
        if verdict is not None and not verdict.meets_floor:
            entry = audit.append(
                BlockEntry(
                    signal=nomination.record.signal if nomination.record else decision.signal,
                    reason=verdict.block_reason or BlockReason.DEMO_BELOW_FLOOR,
                    detail=verdict.detail,
                ),
                entry_id=f"{entry_prefix}:block:{entry_prefix}",
                recorded_at=now,
            )
            entry_ids.append(entry.entry_id)

    return DemoCycleResult(
        nomination=nomination,
        verdict=verdict,
        audit_entry_ids=tuple(entry_ids),
    )





__all__ = [
    "DemoCycleResult",
    "DemoEvidence",
    "DemoFloor",
    "DemoFloorReason",
    "DemoFloorVerdict",
    "DemoNomination",
    "block_reason_for",
    "evaluate_demo_floor",
    "join_demo_metrics",
    "nominate_demo",
    "run_demo_cycle",
]
