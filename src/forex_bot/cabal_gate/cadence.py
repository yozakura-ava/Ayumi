"""cadence.py — GATE-9: post-arming re-evaluation of live signals.

Spec §3 GATE-9: *"live signals are re-evaluated at the ratified cadence against
current evidence. A fail emits ``degraded-live-signal`` into the audit record
plus a disarm recommendation to Ava/Owner. The gate RECOMMENDS removal;
executing it follows Q1/Q2 authority (Owner decides on live signals)."*

Three decisions in this module exist because the loose version of GATE-9 has a
specific, well-known failure mode — a monitor that quietly does nothing:

1. **No default cadence.** :func:`run_re_evaluation` reads
   ``re_evaluation_cadence_seconds`` from the bar's temporal contract and
   refuses outright when it is unbound. There is no "check it hourly" fallback
   and no "if the bar does not say, check on every call" default: a cadence
   nobody ratified is not a slow cadence, it is an undefined one, and the
   fail-closed reading is to not re-evaluate at all (NFR-3). The refusal writes
   **nothing** — not even a record of the refusal, because a GATE-7 write is
   precious and a cadence that does not exist cannot have failed.
2. **Due-ness is read from the record, not from a caller's clock.** The last
   re-evaluation timestamp comes from the store (the most recent ``re-evaluate``
   entry, else the ``arm`` entry that started the obligation), so a caller that
   re-drives the engine cannot reset the schedule by re-calling it, and a
   restart resumes the correct phase.
3. **A recommendation is not a disarm.** The gate emits its disarm
   recommendation through the ``DisarmEntry`` schema with
   ``recommended_by = GATE_ACTOR``, and
   :func:`~cabal_gate.signoff.resolve_live_state` treats that actor's entries as
   advice. Nothing in this module disarms a signal; there is no function here
   that can, and the words "execute the removal" belong to Owner.

GATE-9's obligation is bounded on purpose (spec §2 non-goals): this is periodic
re-evaluation from gate-owned evidence, not position monitoring. Kill
*mechanics* stay with the execution modules.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from .audit import AuditStore, DisarmEntry, ReEvaluateEntry, ReplayedHistory
from .signoff import GATE_ACTOR, SignOffStage, resolve_live_state
from .types import BarVersion, BlockReason, GateDecision, Outcome, SignalRef

#: The audit-record token GATE-9 names. It leads every disarm recommendation's
#: reason so a reader (or a replay) can find the degradations without parsing
#: prose, and it is the string a reviewer greps for when asking "did any live
#: signal ever go bad on record?".
DEGRADED_LIVE_SIGNAL = "degraded-live-signal"

#: Who a gate-emitted recommendation is addressed to. The record names them; the
#: gate does not choose between them.
RECOMMENDATION_RECIPIENTS = ("ava", "owner")


class CadenceStatus(StrEnum):
    """What one call to the cadence engine did."""

    NOT_DUE = "not-due"
    EVALUATED = "evaluated"
    CADENCE_UNBOUND = "cadence-unbound"
    NOT_LIVE = "not-live"


@dataclass(frozen=True)
class CadenceVerdict:
    """What one call to the cadence engine concluded.

    ``recommendation`` is empty unless the signal degraded, and it is advice:
    :attr:`recommends_disarm` names the fact without implying that anything was
    done about it.
    """

    signal: SignalRef
    status: CadenceStatus
    due: bool
    cadence_seconds: int | None
    decision: GateDecision
    detail: str
    next_due: datetime | None = None
    degraded: bool = False
    recommendation: str = ""
    audit_entry_ids: tuple[str, ...] = ()

    @property
    def evaluated(self) -> bool:
        return self.status is CadenceStatus.EVALUATED

    @property
    def recommends_disarm(self) -> bool:
        """True when the gate recommends removal. **Nothing was disarmed.**"""
        return bool(self.recommendation)

    @property
    def fails_closed(self) -> bool:
        """True when the engine refused to run rather than guessing."""
        return self.status in (CadenceStatus.CADENCE_UNBOUND, CadenceStatus.NOT_LIVE)


def _signal_key(signal: SignalRef) -> str:
    return f"{signal.token}/{signal.strategy}/{signal.direction}"


def re_evaluation_cadence_seconds(bar: BarVersion) -> int | None:
    """Owner's GATE-9 cadence, read from the ratified bar.

    ``None`` (or a non-positive number) means unbound. Callers must refuse; this
    module never substitutes a default.
    """
    cadence = bar.temporal.re_evaluation_cadence_seconds
    if cadence is None or cadence <= 0:
        return None
    return cadence


def _last_obligation_at(history: ReplayedHistory, signal: SignalRef) -> datetime | None:
    """When this signal's re-evaluation obligation last ran.

    The most recent ``re-evaluate`` entry wins; failing that, the ``arm`` entry
    that started the obligation. ``None`` means the signal was never armed — the
    caller's business to notice, not this function's to paper over.
    """
    key = _signal_key(signal)
    latest: datetime | None = None
    for entry in history.entries:
        if str(entry.payload.get("signal")) != key:
            continue
        if entry.entry_type.value in ("re-evaluate", "arm"):
            latest = entry.recorded_at
    return latest


def next_due_at(
    history: ReplayedHistory,
    signal: SignalRef,
    *,
    cadence_seconds: int,
) -> datetime | None:
    """When this signal is next due, or ``None`` if it was never armed."""
    last = _last_obligation_at(history, signal)
    if last is None:
        return None
    return last + timedelta(seconds=cadence_seconds)


def _cadence_unbound_decision(signal: SignalRef, bar: BarVersion) -> GateDecision:
    return GateDecision(
        signal=signal,
        outcome=Outcome.BLOCK,
        reason=BlockReason.CADENCE_UNBOUND,
        detail=(
            f"re_evaluation_cadence_seconds is unbound in bar {bar.version}'s temporal "
            "contract; no cadence is guessed and no live signal is re-evaluated against an "
            "interval nobody ratified (NFR-3)"
        ),
        bar_version=bar.version,
        recommendation="have Owner name the re-evaluation cadence in a ratified bar",
    )


def _not_live_decision(signal: SignalRef, bar: BarVersion, stage: SignOffStage) -> GateDecision:
    return GateDecision(
        signal=signal,
        outcome=Outcome.BLOCK,
        reason=BlockReason.LIVE_SIGNAL_NOT_ARMED,
        detail=(
            f"the record places this signal at stage {stage.value}, not armed; a "
            "re-evaluation of a signal that is not live would be a record of nothing "
            "happening"
        ),
        bar_version=bar.version,
        recommendation="no action; only live signals carry the re-evaluation obligation",
    )


def run_re_evaluation(
    *,
    signal: SignalRef,
    bar: BarVersion,
    history: ReplayedHistory,
    decision: GateDecision,
    now: datetime,
    audit: AuditStore | None = None,
    degraded: bool = False,
    entry_prefix: str = "gate9",
) -> CadenceVerdict:
    """Re-evaluate one live signal against current evidence, on the bar's cadence.

    ``decision`` is the *fresh* verdict the caller obtained by re-running the
    normal evaluator against current evidence. This engine does not recompute
    it: the measurement belongs to the evidence pipeline (GATE-1), and the
    cadence engine's whole job is the two questions "is it time?" and "did it
    still hold?".

    ``degraded`` is the caller's explicit degradation flag (GATE-8 silent
    factors). A blocked decision counts as degradation on its own — a live
    signal that no longer clears the bar *is* a degraded live signal — so the
    two routes to a recommendation are the flag and the measurement.

    Four outcomes, and only two of them write:

    * :attr:`CadenceStatus.CADENCE_UNBOUND` — no writes at all;
    * :attr:`CadenceStatus.NOT_LIVE` — no writes; the signal is not armed;
    * :attr:`CadenceStatus.NOT_DUE` — no writes; the cadence has not elapsed;
    * :attr:`CadenceStatus.EVALUATED` — one ``re-evaluate`` entry, plus one
      ``disarm`` **recommendation** entry when the verdict is degraded.
    """
    cadence = re_evaluation_cadence_seconds(bar)
    if cadence is None:
        return CadenceVerdict(
            signal=signal,
            status=CadenceStatus.CADENCE_UNBOUND,
            due=False,
            cadence_seconds=None,
            decision=_cadence_unbound_decision(signal, bar),
            detail="the bar names no re-evaluation cadence; the engine fails closed and writes nothing",
        )

    state = resolve_live_state(history, signal, now=now)
    if state.stage is not SignOffStage.ARMED:
        return CadenceVerdict(
            signal=signal,
            status=CadenceStatus.NOT_LIVE,
            due=False,
            cadence_seconds=cadence,
            decision=_not_live_decision(signal, bar, state.stage),
            detail=f"not live (stage {state.stage.value}); nothing written",
        )

    due_at = next_due_at(history, signal, cadence_seconds=cadence)
    if due_at is not None and now < due_at:
        return CadenceVerdict(
            signal=signal,
            status=CadenceStatus.NOT_DUE,
            due=False,
            cadence_seconds=cadence,
            next_due=due_at,
            decision=decision,
            detail=(
                f"next re-evaluation is due at {due_at.isoformat()} ({cadence}s after the "
                "last obligation); nothing written"
            ),
        )

    is_degraded = bool(degraded or decision.blocked)
    entry_ids: list[str] = []
    if audit is not None:
        entry = audit.append(
            ReEvaluateEntry(
                signal=signal,
                cadence_seconds=cadence,
                outcome=decision.outcome,
                degraded=is_degraded,
            ),
            entry_id=f"{entry_prefix}:re-evaluate:{signal.token}",
            recorded_at=now,
        )
        entry_ids.append(entry.entry_id)
        if is_degraded:
            record_id = str((state.sign_off or {}).get("record_id", ""))
            recommendation = audit.append(
                DisarmEntry(
                    signal=signal,
                    record_id=record_id,
                    reason=f"{DEGRADED_LIVE_SIGNAL}: {decision.detail}",
                    recommended_by=GATE_ACTOR,
                ),
                entry_id=f"{entry_prefix}:disarm-recommend:{signal.token}",
                recorded_at=now,
            )
            entry_ids.append(recommendation.entry_id)

    recommendation_text = ""
    if is_degraded:
        recipients = " and ".join(RECOMMENDATION_RECIPIENTS)
        recommendation_text = (
            f"RECOMMEND removal of {signal} from live to {recipients}: the live signal is "
            f"degraded ({decision.detail}). The gate does not disarm — executing the removal "
            "follows Owner's authority over live signals (Q1/Q2); this record is the "
            "recommendation and nothing else."
        )

    return CadenceVerdict(
        signal=signal,
        status=CadenceStatus.EVALUATED,
        due=True,
        cadence_seconds=cadence,
        next_due=now + timedelta(seconds=cadence),
        decision=decision,
        degraded=is_degraded,
        detail=(
            f"re-evaluated {signal} at the bar's {cadence}s cadence: {decision.outcome.value}"
            f"{' (degraded)' if is_degraded else ''}"
        ),
        recommendation=recommendation_text,
        audit_entry_ids=tuple(entry_ids),
    )


__all__ = [
    "DEGRADED_LIVE_SIGNAL",
    "RECOMMENDATION_RECIPIENTS",
    "CadenceStatus",
    "CadenceVerdict",
    "next_due_at",
    "re_evaluation_cadence_seconds",
    "run_re_evaluation",
]
