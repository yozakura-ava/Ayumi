"""signoff.py — GATE-5: the sign-off workflow and the state machine.

Spec §3 GATE-5: *"one-screen case … Ava reviews and arms/disarms; Owner signs
off EACH signal; nothing auto-advances. An expired sign-off cannot reach the
live state."* This module is that sentence as code.

The central design decision is the one the acceptance check is actually about.
"Real-money state reachable only via unexpired recorded sign-off" is not a
property an in-memory flag can have — a flag is whatever the last caller set,
and a flag checked at emit time says nothing about the moment the consumer
reads the record. So the live state here is a **projection of the audit store**:
:func:`resolve_live_state` replays the record and compares the sign-off's
recorded ``expires_at`` against ``now``. Expiry is therefore structural. There
is no second clock that can disagree with the record, and there is no path that
arms a signal the record does not already support.

The ladder is ordered and every step is a separate act:

    demo cleared the floor
      -> Ava reviews            (a value; nothing is written)
      -> Owner's sign-off       (the first audit entry: SignOffEntry)
      -> arming authorization  (one outbox record + one ArmEntry)
      -> live                   (a projection, re-derivable from the store alone)

Three refusals are load-bearing and each has its own name, so "nothing advanced"
can never be reported as four different failures:

* :attr:`BlockReason.SIGN_OFF_TTL_UNBOUND` — Owner has not named the TTL, so a
  sign-off would have no computable expiry. A sign-off that cannot expire is not
  a time-boxed sign-off (NFR-3).
* :attr:`BlockReason.SIGN_OFF_NOT_RECORDED` — the store has no sign-off for this
  signal. This is the refusal that makes the arming record unforgeable: the
  outbox record cannot be built without a recorded one behind it.
* :attr:`BlockReason.SIGN_OFF_EXPIRED` — recorded, real, and now past its TTL.

**No auto-advance, structurally.** :func:`ava_review` returns a value and writes
nothing; :func:`record_sign_off` is the only path that produces a sign-off
entry, and it refuses unless Ava's review is in hand and unexpired;
:func:`authorize_arming` refuses unless the *store replay* says a sign-off exists
and is unexpired. There is no function here that goes from a case to a live
signal, and no parameter that says "skip review".

This module performs **no writes of its own** — it reaches the two GATE-7 write
surfaces through the store objects it is handed, exactly as :mod:`cabal_gate.demo`
does. It is not in the NFR-2 write allowlist and must not be added to it: slice 4
adds no write surface (GATE-7).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from .audit import ArmEntry, AuditStore, ReplayedHistory, SignOffEntry
from .demo import DemoFloorVerdict
from .outbox import OutboxStore, build_arming_authorization
from .types import (
    BarVersion,
    BlockReason,
    GateDecision,
    GateRecord,
    Outcome,
    SignalRef,
)

#: The actor recorded when the *gate itself* writes a disarm entry. It is the
#: discriminator that keeps a recommendation from behaving like an execution:
#: :func:`resolve_live_state` treats a disarm recommended by the gate as advice
#: (Owner decides, per Q1/Q2) and a disarm recommended by anyone else as an
#: executed removal. Without this distinction the gate would auto-disarm itself
#: the moment it emitted its own GATE-9 recommendation, which is precisely the
#: authority it does not have.
GATE_ACTOR = "cabal-gate"


class SignOffStage(StrEnum):
    """Where one signal sits on the GATE-5 ladder.

    Slice S1 started this machine at the decision level (``Outcome``: pass /
    nominate-demo / block); these are the stages above it, and they are
    derivable from the audit store alone (NFR-4) — which is what lets a restart
    ask the same question the gate asked before it.
    """

    DEMO_VERIFIED = "demo-verified"
    AWAITING_AVA_REVIEW = "awaiting-ava-review"
    AWAITING_OWNER_SIGN_OFF = "awaiting-owner-sign-off"
    SIGNED_OFF = "signed-off"
    ARMED = "armed"
    DISARMED = "disarmed"


class AvaDecision(StrEnum):
    """Ava's verdict on a case, before Owner's sign-off (spec §3 GATE-5)."""

    ARM = "arm"
    DISARM = "disarm"


def _signal_key(signal: SignalRef) -> str:
    return f"{signal.token}/{signal.strategy}/{signal.direction}"


def sign_off_ttl_seconds(bar: BarVersion) -> int | None:
    """Owner's sign-off TTL, read from the ratified bar's temporal contract.

    ``None`` means unbound and callers must refuse. There is no default here and
    no fallback branch: inventing a TTL would be an NFR-3 violation with real
    money on the other end of it.
    """
    return bar.temporal.sign_off_ttl_seconds


# ---------------------------------------------------------------------------
# Ava's review — a value, never an entry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AvaReview:
    """The result of Ava reviewing a case that already cleared the demo floor.

    Ava's verdict is a *value* here on purpose. The seven audit entry types were
    all fixed in slice S2 and are closed-world validated; none of them means
    "a reviewer looked at this and sent it forward", and inventing an eighth
    would re-open a HIGH finding from S2's review to record a step that changes
    no durable fact. What Ava decides *is* durable when she disarms — that is
    emitted through the existing ``DisarmEntry`` by the caller.
    """

    signal: SignalRef
    bar_version: str
    decision: AvaDecision
    stage: SignOffStage
    ttl_seconds: int | None
    expires_at: datetime | None
    detail: str
    block_reason: BlockReason | None = None

    @property
    def advanced(self) -> bool:
        """True when Ava put the case forward, or halted it herself.

        A disarm is a successful review with a different answer — it is not a
        failure of the workflow, and it must not read as one.
        """
        return self.block_reason is None

    @property
    def awaiting_sign_off(self) -> bool:
        return self.advanced and self.decision is AvaDecision.ARM

    @property
    def gate_decision(self) -> GateDecision:
        """The same refusal as a :class:`~cabal_gate.types.GateDecision`.

        So a refusal reads identically here, in the case artifact, and in the
        audit record — the demo module's ``block_reason_for`` discipline, applied
        to the sign-off ladder.
        """
        if self.advanced:
            return GateDecision(
                signal=self.signal,
                outcome=Outcome.PASS,
                reason=None,
                detail=self.detail,
                bar_version=self.bar_version,
                recommendation=(
                    "awaiting Owner's per-signal sign-off"
                    if self.decision is AvaDecision.ARM
                    else "halted by Ava at review; no sign-off is requested"
                ),
            )
        return GateDecision(
            signal=self.signal,
            outcome=Outcome.BLOCK,
            reason=self.block_reason,
            detail=self.detail,
            bar_version=self.bar_version,
            recommendation="hold; nothing advances",
        )


def ava_review(
    *,
    signal: SignalRef,
    bar: BarVersion,
    demo_verdict: DemoFloorVerdict,
    decision: AvaDecision,
    now: datetime,
    ava_by: str = "ava",
) -> AvaReview:
    """Ava reviews a demo-cleared case. Writes nothing; returns the next stage.

    Refusals, in order — demo sufficiency first, because a case that never
    cleared the demo floor is not a case to review for money:

    * the demo verdict does not authorize sign-off, carrying the demo stage's own
      named reason across (below-floor / zero-fill / expired stay distinct);
    * the bar's sign-off TTL is unbound (NFR-3).

    A review that is not refused expires ``now + TTL``; that deadline is what
    Owner's sign-off later inherits, and what :func:`resolve_live_state`
    ultimately compares against.
    """
    if not demo_verdict.authorizes_sign_off:
        return AvaReview(
            signal=signal,
            bar_version=bar.version,
            decision=decision,
            stage=SignOffStage.DEMO_VERIFIED,
            ttl_seconds=None,
            expires_at=None,
            detail=(
                f"demo evidence did not authorize sign-off ({demo_verdict.reason.value}: "
                f"{demo_verdict.detail}); a case below the demo floor is not reviewed for real money"
            ),
            block_reason=demo_verdict.block_reason or BlockReason.DEMO_BELOW_FLOOR,
        )

    ttl = sign_off_ttl_seconds(bar)
    if ttl is None:
        return AvaReview(
            signal=signal,
            bar_version=bar.version,
            decision=decision,
            stage=SignOffStage.DEMO_VERIFIED,
            ttl_seconds=None,
            expires_at=None,
            detail=(
                "sign_off_ttl_seconds is unbound in the bar's temporal contract; a sign-off "
                "with no computable expiry is not a time-boxed sign-off, so the case is not "
                "put forward for one"
            ),
            block_reason=BlockReason.SIGN_OFF_TTL_UNBOUND,
        )

    if decision is AvaDecision.DISARM:
        return AvaReview(
            signal=signal,
            bar_version=bar.version,
            decision=AvaDecision.DISARM,
            stage=SignOffStage.DISARMED,
            ttl_seconds=ttl,
            expires_at=now + timedelta(seconds=ttl),
            detail=f"{ava_by} disarmed the case at review; no sign-off is requested",
        )

    return AvaReview(
        signal=signal,
        bar_version=bar.version,
        decision=AvaDecision.ARM,
        stage=SignOffStage.AWAITING_OWNER_SIGN_OFF,
        ttl_seconds=ttl,
        expires_at=now + timedelta(seconds=ttl),
        detail=(
            f"{ava_by} reviewed {signal} and put it forward for Owner's sign-off; "
            f"the sign-off TTL from bar {bar.version} is {ttl}s"
        ),
    )


# ---------------------------------------------------------------------------
# Owner's sign-off — the first durable step
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SignOffResult:
    """The outcome of asking Owner to sign off one signal."""

    signal: SignalRef
    decision: GateDecision
    stage: SignOffStage
    entry: SignOffEntry | None
    audit_entry_ids: tuple[str, ...] = ()

    @property
    def signed_off(self) -> bool:
        return self.entry is not None

    @property
    def expires_at(self) -> datetime | None:
        return None if self.entry is None else self.entry.expires_at


def _refusal(
    signal: SignalRef,
    bar: BarVersion,
    reason: BlockReason,
    detail: str,
    *,
    recommendation: str,
    stage: SignOffStage = SignOffStage.AWAITING_AVA_REVIEW,
) -> SignOffResult:
    return SignOffResult(
        signal=signal,
        decision=GateDecision(
            signal=signal,
            outcome=Outcome.BLOCK,
            reason=reason,
            detail=detail,
            bar_version=bar.version,
            recommendation=recommendation,
        ),
        stage=stage,
        entry=None,
    )


def owner_sign_off(
    *,
    signal: SignalRef,
    bar: BarVersion,
    review: AvaReview,
    history: ReplayedHistory,
    now: datetime,
    record_id: str,
    signed_by: str = "owner",
) -> SignOffResult:
    """Owner's per-signal sign-off — pure; returns the entry, writes nothing.

    Ordering is enforced from three sides, because any one of them alone is
    bypassable by a caller that constructs the next step directly:

    * Ava's review must be in hand and must have put the case forward;
    * the store replay must not already show this signal signed off, armed, or
      disarmed;
    * the TTL is read from the **bar**, not from the review value, so a caller
      cannot lengthen Owner's window by passing a longer one in.

    The signer is recorded verbatim. Nothing in this gate checks that
    ``signed_by`` *is* Owner — that is an authority question, and this slice
    records who claimed it rather than pretending to verify an identity.
    """
    if not review.advanced:
        return _refusal(
            signal,
            bar,
            review.block_reason or BlockReason.SIGN_OFF_OUT_OF_ORDER,
            f"the case was never put forward for sign-off: {review.detail}",
            recommendation="hold; no sign-off is requested",
        )
    if review.decision is AvaDecision.DISARM:
        return _refusal(
            signal,
            bar,
            BlockReason.SIGN_OFF_OUT_OF_ORDER,
            "Ava disarmed the case at review; a disarmed case cannot be signed off",
            recommendation="hold; Ava's review stands",
            stage=SignOffStage.DISARMED,
        )

    current = resolve_live_state(history, signal, now=now)
    if current.stage in (SignOffStage.SIGNED_OFF, SignOffStage.ARMED, SignOffStage.DISARMED):
        return _refusal(
            signal,
            bar,
            BlockReason.SIGN_OFF_OUT_OF_ORDER,
            f"the record already places this signal at stage {current.stage.value}; "
            "a second sign-off would rewrite history rather than add to it",
            recommendation="hold; the existing record governs",
            stage=current.stage,
        )

    ttl = sign_off_ttl_seconds(bar)
    if ttl is None:
        return _refusal(
            signal,
            bar,
            BlockReason.SIGN_OFF_TTL_UNBOUND,
            "sign_off_ttl_seconds is unbound in the bar's temporal contract; "
            "no sign-off is recorded against an uncomputable lifetime",
            recommendation="have Owner name the TTL in a ratified bar",
        )

    entry = SignOffEntry(
        signal=signal,
        record_id=record_id,
        signed_by=signed_by,
        ttl_seconds=ttl,
        expires_at=now + timedelta(seconds=ttl),
    )
    return SignOffResult(
        signal=signal,
        decision=GateDecision(
            signal=signal,
            outcome=Outcome.PASS,
            reason=None,
            detail=(
                f"{signed_by} signed off {signal} against bar {bar.version}; "
                f"the authorization expires {entry.expires_at.isoformat()} (TTL {ttl}s)"
            ),
            bar_version=bar.version,
            recommendation="Ava may now authorize arming; nothing advances without that record",
        ),
        stage=SignOffStage.SIGNED_OFF,
        entry=entry,
    )


def record_sign_off(
    *,
    audit: AuditStore,
    signal: SignalRef,
    bar: BarVersion,
    review: AvaReview,
    history: ReplayedHistory,
    now: datetime,
    record_id: str,
    signed_by: str = "owner",
) -> SignOffResult:
    """Owner's sign-off, recorded. The first durable step of the ladder.

    ``history`` is the replay of the store *before* this call; a caller that
    wants the freshest answer re-reads it after appending. The entry id is
    derived from ``record_id`` so a re-run of the same sign-off does not write a
    second, differently-named line for one human act.
    """
    result = owner_sign_off(
        signal=signal,
        bar=bar,
        review=review,
        history=history,
        now=now,
        record_id=record_id,
        signed_by=signed_by,
    )
    if result.entry is None:
        return result
    entry = audit.append(
        result.entry,
        entry_id=f"sign-off:{record_id}",
        recorded_at=now,
    )
    return SignOffResult(
        signal=result.signal,
        decision=result.decision,
        stage=result.stage,
        entry=result.entry,
        audit_entry_ids=(entry.entry_id,),
    )


# ---------------------------------------------------------------------------
# Arming
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArmingResult:
    """The outcome of authorizing one signal to arm."""

    signal: SignalRef
    decision: GateDecision
    stage: SignOffStage
    record: GateRecord | None
    emitted: bool
    audit_entry_ids: tuple[str, ...] = ()

    @property
    def armed(self) -> bool:
        """True when an arming authorization is on the outbox.

        ``emitted=False`` still counts: the record is there, it was simply
        already on disk. What this produces is an authorization, never an order.
        """
        return self.record is not None


def authorize_arming(
    *,
    signal: SignalRef,
    bar: BarVersion,
    history: ReplayedHistory,
    outbox: OutboxStore,
    now: datetime,
    record_id: str,
    audit: AuditStore | None = None,
    authorized_by: str = "owner",
) -> ArmingResult:
    """Emit the ONE outbox arming authorization this ladder is allowed to emit.

    Every precondition is read from the **store replay**, not from arguments:
    the sign-off must exist there, be unexpired at ``now``, and carry the same
    ``record_id``. That is what makes "no unsigned path to money" true rather
    than asserted — a caller cannot hand this function a sign-off it never
    recorded, because a hand-made object is not in the record.

    The arming record inherits the sign-off's **remaining** lifetime. An
    authorization must not outlive the human authority that created it, and the
    GATE-10 consumer refuses an expired record anyway; inheriting makes the
    record honest on its own terms rather than only when someone re-checks it.
    """
    state = resolve_live_state(history, signal, now=now)

    if state.stage is SignOffStage.ARMED:
        return _already_armed(signal, bar, state, outbox, record_id)
    if state.stage is SignOffStage.DISARMED:
        return _arming_refusal(
            signal,
            bar,
            BlockReason.SIGN_OFF_OUT_OF_ORDER,
            f"the record shows this signal disarmed ({state.detail}); a disarmed signal "
            "is not re-armed by this workflow",
            "hold; Owner's authority is required to bring it back",
            stage=SignOffStage.DISARMED,
        )

    if state.sign_off is None:
        return _arming_refusal(
            signal,
            bar,
            BlockReason.SIGN_OFF_NOT_RECORDED,
            f"no sign-off is on record for this signal ({state.detail}); the arming path "
            "refuses to authorize real money without a recorded sign-off",
            "hold; nothing advances without Owner's recorded sign-off",
            stage=SignOffStage.AWAITING_OWNER_SIGN_OFF,
        )

    if state.reason is BlockReason.SIGN_OFF_EXPIRED:
        return _arming_refusal(
            signal,
            bar,
            BlockReason.SIGN_OFF_EXPIRED,
            f"the recorded sign-off expired at {state.expires_at.isoformat() if state.expires_at else 'unknown'} "
            f"({state.detail}); an expired sign-off cannot reach the live state",
            "hold; a fresh sign-off is required",
            stage=SignOffStage.SIGNED_OFF,
        )

    if str(state.sign_off.get("record_id")) != record_id:
        return _arming_refusal(
            signal,
            bar,
            BlockReason.SIGN_OFF_OUT_OF_ORDER,
            f"the recorded sign-off is for record {state.sign_off.get('record_id')!r}, "
            f"not {record_id!r}; an arming record must carry its sign-off's identity",
            "hold; the recorded sign-off governs",
            stage=SignOffStage.SIGNED_OFF,
        )

    expires_at = state.expires_at
    if expires_at is None:  # pragma: no cover — a sign-off entry always carries one
        return _arming_refusal(
            signal,
            bar,
            BlockReason.SIGN_OFF_NOT_RECORDED,
            "the recorded sign-off carries no expiry; the record cannot be vouched for",
            "hold",
            stage=SignOffStage.SIGNED_OFF,
        )

    ttl_seconds = max(1, int((expires_at - now).total_seconds()))
    record = build_arming_authorization(
        signal=signal,
        bar_version=bar.version,
        issued_at=now,
        ttl_seconds=ttl_seconds,
        record_id=record_id,
        ratified=True,
    )
    emission = outbox.emit(record)

    entry_ids: list[str] = []
    if audit is not None:
        entry = audit.append(
            ArmEntry(
                signal=signal,
                record_id=record_id,
                authorized_by=authorized_by,
                bar_version=bar.version,
            ),
            entry_id=f"arm:{record_id}",
            recorded_at=now,
        )
        entry_ids.append(entry.entry_id)

    return ArmingResult(
        signal=signal,
        decision=GateDecision(
            signal=signal,
            outcome=Outcome.PASS,
            reason=None,
            detail=(
                f"arming authorization {record_id} emitted against bar {bar.version}; "
                f"it inherits the sign-off's remaining {ttl_seconds}s and expires "
                f"{record.expires_at.isoformat()}"
            ),
            bar_version=bar.version,
            recommendation=(
                "the execution modules may consume this record (GATE-10); "
                "post-arming re-evaluation follows at the bar's cadence (GATE-9)"
            ),
        ),
        stage=SignOffStage.ARMED,
        record=emission.record,
        emitted=emission.emitted,
        audit_entry_ids=tuple(entry_ids),
    )


def _already_armed(
    signal: SignalRef,
    bar: BarVersion,
    state: LiveState,
    outbox: OutboxStore,
    record_id: str,
) -> ArmingResult:
    """Re-driving an already-armed signal is idempotent, not an error."""
    record = outbox.get(record_id)
    return ArmingResult(
        signal=signal,
        decision=GateDecision(
            signal=signal,
            outcome=Outcome.PASS,
            reason=None,
            detail=f"the record already places this signal at stage armed ({state.detail})",
            bar_version=bar.version,
            recommendation="no action; the existing authorization governs",
        ),
        stage=SignOffStage.ARMED,
        record=record,
        emitted=False,
    )


def _arming_refusal(
    signal: SignalRef,
    bar: BarVersion,
    reason: BlockReason,
    detail: str,
    recommendation: str,
    *,
    stage: SignOffStage,
) -> ArmingResult:
    return ArmingResult(
        signal=signal,
        decision=GateDecision(
            signal=signal,
            outcome=Outcome.BLOCK,
            reason=reason,
            detail=detail,
            bar_version=bar.version,
            recommendation=recommendation,
        ),
        stage=stage,
        record=None,
        emitted=False,
    )


# ---------------------------------------------------------------------------
# The projection — the live state, derived from the store alone (NFR-4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LiveState:
    """Where one signal stands according to the audit record, and nothing else.

    ``live`` is deliberately *not* the same question as ``stage``. A signal can
    be at stage ARMED (the record says it was armed) and still not be live,
    because the sign-off that carried the authority has since expired. The
    conservative reading wins: past the TTL the gate stops treating the record
    as current authority and refuses to call the signal live. That is a refusal
    to *advance*, not an executed disarm — nothing is removed from the record,
    and Owner still owns what happens to a signal already on the money.
    """

    signal: SignalRef
    stage: SignOffStage
    live: bool
    detail: str
    expires_at: datetime | None = None
    sign_off: Mapping[str, Any] | None = None
    reason: BlockReason | None = None
    disarm_recommendations: tuple[Mapping[str, Any], ...] = ()

    @property
    def authorizes_arming(self) -> bool:
        """True when a recorded, unexpired sign-off is ready to be authorized."""
        return self.stage is SignOffStage.SIGNED_OFF and self.reason is None


def _payloads_for(history: ReplayedHistory, signal: SignalRef, entry_type: str) -> tuple[Mapping[str, Any], ...]:
    key = _signal_key(signal)
    return tuple(
        entry.payload
        for entry in history.entries
        if entry.entry_type.value == entry_type and str(entry.payload.get("signal")) == key
    )


def resolve_live_state(
    history: ReplayedHistory,
    signal: SignalRef,
    *,
    now: datetime,
) -> LiveState:
    """Reconstruct one signal's live state from the audit store alone (NFR-4).

    This is the function the acceptance check is written against, and it is
    also what a restart calls: give it the replay and the clock, get back the
    answer, with no in-process state carried across.

    Order is the record's order, never a bucket-per-type guess. That matters for
    the disarm case in particular — a recommendation and a later executed
    disarm are the same entry type and only their order and their
    ``recommended_by`` tell them apart.
    """
    sign_offs = _payloads_for(history, signal, "sign-off")
    arms = _payloads_for(history, signal, "arm")
    disarms = _payloads_for(history, signal, "disarm")
    recommendations = tuple(d for d in disarms if str(d.get("recommended_by")) == GATE_ACTOR)
    executed = tuple(d for d in disarms if str(d.get("recommended_by")) != GATE_ACTOR)

    if executed:
        latest = executed[-1]
        return LiveState(
            signal=signal,
            stage=SignOffStage.DISARMED,
            live=False,
            detail=f"disarmed on record by {latest.get('recommended_by')!r}: {latest.get('reason')}",
            sign_off=sign_offs[-1] if sign_offs else None,
            reason=None,
            disarm_recommendations=recommendations,
        )

    if not sign_offs:
        return LiveState(
            signal=signal,
            stage=SignOffStage.DEMO_VERIFIED,
            live=False,
            detail="no sign-off is on record; the case has not reached Owner",
            reason=BlockReason.SIGN_OFF_NOT_RECORDED,
            disarm_recommendations=recommendations,
        )

    sign_off = sign_offs[-1]
    expires_at = datetime.fromisoformat(str(sign_off["expires_at"]))
    if now >= expires_at:
        return LiveState(
            signal=signal,
            stage=SignOffStage.SIGNED_OFF if not arms else SignOffStage.ARMED,
            live=False,
            detail=(
                f"the recorded sign-off by {sign_off.get('signed_by')!r} expired at "
                f"{expires_at.isoformat()}; an expired sign-off cannot authorize real money"
            ),
            expires_at=expires_at,
            sign_off=sign_off,
            reason=BlockReason.SIGN_OFF_EXPIRED,
            disarm_recommendations=recommendations,
        )

    if not arms:
        return LiveState(
            signal=signal,
            stage=SignOffStage.SIGNED_OFF,
            live=False,
            detail=(
                f"signed off by {sign_off.get('signed_by')!r}; no arming authorization "
                "is on record yet"
            ),
            expires_at=expires_at,
            sign_off=sign_off,
            reason=None,
            disarm_recommendations=recommendations,
        )

    return LiveState(
        signal=signal,
        stage=SignOffStage.ARMED,
        live=True,
        detail=(
            f"armed on record under sign-off {sign_off.get('record_id')!r} "
            f"(valid until {expires_at.isoformat()})"
        ),
        expires_at=expires_at,
        sign_off=sign_off,
        reason=None,
        disarm_recommendations=recommendations,
    )


__all__ = [
    "GATE_ACTOR",
    "ArmingResult",
    "AvaDecision",
    "AvaReview",
    "LiveState",
    "SignOffResult",
    "SignOffStage",
    "authorize_arming",
    "ava_review",
    "owner_sign_off",
    "record_sign_off",
    "resolve_live_state",
    "sign_off_ttl_seconds",
]
