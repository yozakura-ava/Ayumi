"""Slice S4 acceptance checks (spec §9 S4): GATE-5 sign-off workflow,
GATE-9 post-arming re-evaluation, and the NFR-4 full-replay capstone.

The acceptance checks the spec names for this slice are:

* **GATE-5** — real-money state reachable ONLY via an unexpired recorded
  sign-off, as a state machine, with an expired-TTL fixture. The hostile
  fixtures §9 lists for the stage above are carried in too (below-floor demo
  evidence, unbound TTL), because a ladder whose rungs are individually
  untested is a ladder with gaps.
* **GATE-9** — the cadence engine emits ``degraded-live-signal`` plus a
  recommendation on fixture decay, and there is **no auto-disarm** anywhere:
  the negative direction (a recommendation must not disarm) is asserted as
  directly as the positive one, because it is the failure that would move
  money without Owner.
* **NFR-4** — the whole decision chain reconstructable from the audit store
  alone, including the negative case, through slice S1's ``registry.restore()``
  seam.

Two carry-forwards from Rin's slice-3 review ride along: LOW-3 (the I001
import-sort finding introduced in S3) and LOW-4 (the untested missing-key
decode refusal in ``outbox.py``).
"""

from __future__ import annotations

import ast
import pathlib
from datetime import datetime, timedelta

import pytest
from cabal_gate import __file__ as pkg_init
from cabal_gate.audit import (
    AuditStore,
    AuditStoreError,
    DisarmEntry,
    EvaluateEntry,
    ReplayedHistory,
    restore_bar_registry,
)
from cabal_gate.bar import BarRegistry
from cabal_gate.cadence import (
    DEGRADED_LIVE_SIGNAL,
    CadenceStatus,
    next_due_at,
    run_re_evaluation,
)
from cabal_gate.consumer import OutboxConsumer
from cabal_gate.demo import DemoFloor, DemoFloorReason, evaluate_demo_floor, run_demo_cycle
from cabal_gate.evaluation import DryRunEvaluator
from cabal_gate.outbox import OutboxStore
from cabal_gate.signoff import (
    GATE_ACTOR,
    AvaDecision,
    SignOffStage,
    authorize_arming,
    ava_review,
    record_sign_off,
    resolve_live_state,
)
from cabal_gate.types import (
    BarStatus,
    BlockReason,
    GateDecision,
    Outcome,
    TemporalContract,
)

from tests.unit.cabal_gate.conftest import NOW, SIGNAL, UTC, make_bar
from tests.unit.cabal_gate.test_demo_stage import demo_evidence, rated_bar
from tests.unit.cabal_gate.test_evidence import ALLOWED_WRITE_MODULES, scan_write_violations

#: Owner's temporal contract for this slice's fixtures: the S3 demo floor plus
#: the two S4 numbers (sign-off TTL, re-evaluation cadence). Values stand in
#: for his decisions — the library default leaves them unbound and fails closed.
TEMPORAL = TemporalContract(
    evidence_window_max_age_seconds=60 * 60 * 24 * 45,
    demo_evidence_max_age_seconds=60 * 60 * 24 * 30,
    sign_off_ttl_seconds=60 * 60 * 24 * 7,
    bar_expiry_seconds=60 * 60 * 24 * 90,
    heartbeat_bound_seconds=300,
    demo_floor_min_fills=10,
    demo_floor_min_duration_seconds=60 * 60 * 24 * 14,
    demo_floor_max_slippage=0.005,
    re_evaluation_cadence_seconds=3600,
    grandfathering_ratified=True,
)

#: The cadence, restated so a test that changes a TTL does not silently move it.
CADENCE = 3600
SIGN_OFF_RECORD_ID = "arm-sig-1"


def _bar(**temporal_overrides: object):
    """An ACTIVE, ratified bar carrying this slice's temporal contract."""
    temporal = TemporalContract(**{**_temporal_kwargs(TEMPORAL), **temporal_overrides})
    return rated_bar(temporal=temporal)


def _temporal_kwargs(temporal: TemporalContract) -> dict[str, object]:
    return {
        "evidence_window_max_age_seconds": temporal.evidence_window_max_age_seconds,
        "demo_evidence_max_age_seconds": temporal.demo_evidence_max_age_seconds,
        "sign_off_ttl_seconds": temporal.sign_off_ttl_seconds,
        "bar_expiry_seconds": temporal.bar_expiry_seconds,
        "heartbeat_bound_seconds": temporal.heartbeat_bound_seconds,
        "demo_floor_min_fills": temporal.demo_floor_min_fills,
        "demo_floor_min_duration_seconds": temporal.demo_floor_min_duration_seconds,
        "demo_floor_max_slippage": temporal.demo_floor_max_slippage,
        "re_evaluation_cadence_seconds": temporal.re_evaluation_cadence_seconds,
        "grandfathering_ratified": temporal.grandfathering_ratified,
    }


def _history(audit: AuditStore):
    """The store's replay, or an empty history when nothing has been written.

    ``AuditStore.replay()`` refuses an *absent* store (GATE-6/NFR-4: an
    unreadable record must not be decided against). That refusal is correct and
    stays — but "no entries yet" is not the same fact as "corrupt", so a caller
    driving a ladder from the very start reads an empty
    :class:`~cabal_gate.audit.ReplayedHistory` rather than being told the store
    is broken. The gate's own entry point for the unhappy case is
    :func:`~cabal_gate.audit.require_healthy_store`.
    """
    return audit.replay() if audit.exists() else ReplayedHistory()


@pytest.fixture
def audit(tmp_path: pathlib.Path) -> AuditStore:
    return AuditStore(tmp_path / "audit" / "gate-audit.jsonl")


@pytest.fixture
def outbox(tmp_path: pathlib.Path) -> OutboxStore:
    return OutboxStore(tmp_path / "outbox" / "gate-outbox.jsonl")


def sufficient_demo(sig=SIGNAL):
    """A demo verdict that authorizes sign-off (12 fills, 0.002 slippage)."""
    return evaluate_demo_floor(demo_evidence(), DemoFloor.from_temporal(TEMPORAL), now=NOW)


def blocked_fresh_evaluation(sig=SIGNAL) -> GateDecision:
    """A fresh evaluation of a signal that has decayed below its bar."""
    return GateDecision(
        signal=sig,
        outcome=Outcome.BLOCK,
        reason=BlockReason.BELOW_BAR,
        detail="win_rate 0.31 < required 0.4500 — the live signal no longer clears its bar",
        bar_version="bar-1.0.0",
        recommendation="recommend removal; Owner decides",
    )


def passing_fresh_evaluation(sig=SIGNAL) -> GateDecision:
    return GateDecision(
        signal=sig,
        outcome=Outcome.PASS,
        reason=None,
        detail="still clears bar-1.0.0 on current evidence",
        bar_version="bar-1.0.0",
        recommendation="remain live",
    )


# ---------------------------------------------------------------------------
# GATE-5 — the ladder, one rung at a time
# ---------------------------------------------------------------------------


def test_the_ladder_runs_case_review_sign_off_arming(audit, outbox):
    """The whole path, and each rung leaves exactly the record it claims to."""
    bar = _bar()
    review = ava_review(
        signal=SIGNAL,
        bar=bar,
        demo_verdict=sufficient_demo(),
        decision=AvaDecision.ARM,
        now=NOW,
    )
    assert review.advanced and review.awaiting_sign_off
    assert review.stage is SignOffStage.AWAITING_OWNER_SIGN_OFF
    assert review.ttl_seconds == TEMPORAL.sign_off_ttl_seconds
    assert not audit.path.exists(), "Ava's review is a value; nothing is written yet"

    sign_off = record_sign_off(
        audit=audit,
        signal=SIGNAL,
        bar=bar,
        review=review,
        history=_history(audit),
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    assert sign_off.signed_off
    assert sign_off.expires_at == NOW + timedelta(seconds=TEMPORAL.sign_off_ttl_seconds or 0)

    arming = authorize_arming(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        outbox=outbox,
        audit=audit,
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    assert arming.armed and arming.emitted
    assert arming.stage is SignOffStage.ARMED
    assert len(outbox.path.read_text().strip().splitlines()) == 1, "GATE-7: one outbox record"

    state = resolve_live_state(_history(audit), SIGNAL, now=NOW)
    assert state.live and state.stage is SignOffStage.ARMED
    assert state.expires_at == sign_off.expires_at


def test_nothing_auto_advances_without_avas_review(audit, outbox):
    """A refused review leaves no sign-off to authorize from."""
    bar = _bar()
    never_reviewed = ava_review(
        signal=SIGNAL,
        bar=bar,
        demo_verdict=evaluate_demo_floor(
            demo_evidence(fills=2), DemoFloor.from_temporal(TEMPORAL), now=NOW
        ),
        decision=AvaDecision.ARM,
        now=NOW,
    )
    assert not never_reviewed.advanced
    assert never_reviewed.block_reason is BlockReason.DEMO_BELOW_FLOOR

    sign_off = record_sign_off(
        audit=audit,
        signal=SIGNAL,
        bar=bar,
        review=never_reviewed,
        history=_history(audit),
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    assert not sign_off.signed_off
    assert sign_off.decision.reason is BlockReason.DEMO_BELOW_FLOOR
    assert not audit.path.exists(), "a refused sign-off writes nothing"

    arming = authorize_arming(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        outbox=outbox,
        audit=audit,
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    assert not arming.armed
    assert arming.decision.reason is BlockReason.SIGN_OFF_NOT_RECORDED
    assert not outbox.path.exists()


def test_arming_is_refused_without_a_recorded_sign_off(audit, outbox):
    """The refusal that makes "no unsigned path to money" a property."""
    bar = _bar()
    arming = authorize_arming(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        outbox=outbox,
        audit=audit,
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    assert arming.decision.outcome is Outcome.BLOCK
    assert arming.decision.reason is BlockReason.SIGN_OFF_NOT_RECORDED
    assert not outbox.path.exists()

    state = resolve_live_state(_history(audit), SIGNAL, now=NOW)
    assert not state.live
    assert state.stage is SignOffStage.DEMO_VERIFIED


def test_an_expired_sign_off_cannot_reach_the_live_state(audit, outbox):
    """The expired-TTL fixture. State-machine enforced, not time-of-check luck.

    The sign-off is real, recorded, and was valid — 60 seconds ago. That is the
    fixture spec §9 asks for, and the point is that the refusal comes from the
    store projection rather than from anything the caller checked by hand.
    """
    bar = _bar(sign_off_ttl_seconds=60)
    review = ava_review(
        signal=SIGNAL, bar=bar, demo_verdict=sufficient_demo(), decision=AvaDecision.ARM, now=NOW
    )
    sign_off = record_sign_off(
        audit=audit,
        signal=SIGNAL,
        bar=bar,
        review=review,
        history=_history(audit),
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    assert sign_off.signed_off

    later = NOW + timedelta(seconds=61)
    state = resolve_live_state(_history(audit), SIGNAL, now=later)
    assert not state.live
    assert state.reason is BlockReason.SIGN_OFF_EXPIRED

    arming = authorize_arming(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        outbox=outbox,
        audit=audit,
        now=later,
        record_id=SIGN_OFF_RECORD_ID,
    )
    assert not arming.armed
    assert arming.decision.reason is BlockReason.SIGN_OFF_EXPIRED
    assert not outbox.path.exists()


def test_a_record_armed_under_a_sign_off_dies_with_that_sign_off(audit, outbox):
    """Even a record that *was* armed stops counting once its sign-off expires.

    The other half of the expired-TTL fixture, and the one a reviewer should
    look hardest at: this is not an auto-disarm (nothing is removed from the
    record — the stage still reads ARMED), it is the projection refusing to call
    the signal live on expired authority. GATE-10's consumer refuses the same
    record on the same clock.
    """
    bar = _bar(sign_off_ttl_seconds=60)
    review = ava_review(
        signal=SIGNAL, bar=bar, demo_verdict=sufficient_demo(), decision=AvaDecision.ARM, now=NOW
    )
    record_sign_off(
        audit=audit,
        signal=SIGNAL,
        bar=bar,
        review=review,
        history=_history(audit),
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    authorize_arming(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        outbox=outbox,
        audit=audit,
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    assert resolve_live_state(_history(audit), SIGNAL, now=NOW).live

    later = NOW + timedelta(seconds=61)
    expired = resolve_live_state(_history(audit), SIGNAL, now=later)
    assert expired.stage is SignOffStage.ARMED, "nothing was disarmed; the record stands"
    assert not expired.live and expired.reason is BlockReason.SIGN_OFF_EXPIRED

    consumed = OutboxConsumer().arming_authorizations(outbox.read_records(), now=later)
    assert consumed[0].decision.allowed is False


def test_an_unbound_sign_off_ttl_refuses_before_any_review(audit, outbox):
    """NFR-3: no named TTL means no sign-off, and the demo floor is not the gate."""
    bar = _bar(sign_off_ttl_seconds=None)
    review = ava_review(
        signal=SIGNAL, bar=bar, demo_verdict=sufficient_demo(), decision=AvaDecision.ARM, now=NOW
    )
    assert not review.advanced
    assert review.block_reason is BlockReason.SIGN_OFF_TTL_UNBOUND
    assert "unbound" in review.detail
    assert not audit.path.exists() and not outbox.path.exists()


def test_an_arming_record_must_carry_its_sign_off_record_id(audit, outbox):
    """Identity is checked, not just existence: another record's sign-off will not do."""
    bar = _bar()
    review = ava_review(
        signal=SIGNAL, bar=bar, demo_verdict=sufficient_demo(), decision=AvaDecision.ARM, now=NOW
    )
    record_sign_off(
        audit=audit,
        signal=SIGNAL,
        bar=bar,
        review=review,
        history=_history(audit),
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    arming = authorize_arming(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        outbox=outbox,
        audit=audit,
        now=NOW,
        record_id="arm-someone-else",
    )
    assert not arming.armed
    assert arming.decision.reason is BlockReason.SIGN_OFF_OUT_OF_ORDER


def test_a_second_sign_off_is_refused_rather_than_appending_history(audit, outbox):
    """The ladder does not re-run. A duplicate sign-off is out of order."""
    bar = _bar()
    review = ava_review(
        signal=SIGNAL, bar=bar, demo_verdict=sufficient_demo(), decision=AvaDecision.ARM, now=NOW
    )
    record_sign_off(
        audit=audit,
        signal=SIGNAL,
        bar=bar,
        review=review,
        history=_history(audit),
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    again = record_sign_off(
        audit=audit,
        signal=SIGNAL,
        bar=bar,
        review=review,
        history=_history(audit),
        now=NOW + timedelta(minutes=5),
        record_id="arm-sig-2",
    )
    assert not again.signed_off
    assert again.decision.reason is BlockReason.SIGN_OFF_OUT_OF_ORDER
    assert len(audit.replay().sign_offs) == 1


def test_the_arming_record_is_consumable_by_the_g10_consumer(audit, outbox):
    """The integration seam this whole slice exists to feed."""
    bar = _bar()
    review = ava_review(
        signal=SIGNAL, bar=bar, demo_verdict=sufficient_demo(), decision=AvaDecision.ARM, now=NOW
    )
    record_sign_off(
        audit=audit,
        signal=SIGNAL,
        bar=bar,
        review=review,
        history=_history(audit),
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    authorize_arming(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        outbox=outbox,
        audit=audit,
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    consumer = OutboxConsumer()
    first = consumer.arming_authorizations(outbox.read_records(), now=NOW)
    assert first[0].decision.allowed is True
    # Re-delivery is idempotent: one record id, one effect.
    second = consumer.arming_authorizations(outbox.read_records(), now=NOW)
    assert second[0].replayed is True and len(consumer) == 1


# ---------------------------------------------------------------------------
# GATE-9 — post-arming re-evaluation
# ---------------------------------------------------------------------------


def _armed_signal(audit, outbox, *, bar=None, now=NOW, cadence=CADENCE):
    """Drive one signal all the way to ARMED, and return its bar."""
    bar = bar or _bar(re_evaluation_cadence_seconds=cadence)
    review = ava_review(
        signal=SIGNAL, bar=bar, demo_verdict=sufficient_demo(), decision=AvaDecision.ARM, now=now
    )
    record_sign_off(
        audit=audit,
        signal=SIGNAL,
        bar=bar,
        review=review,
        history=_history(audit),
        now=now,
        record_id=SIGN_OFF_RECORD_ID,
    )
    authorize_arming(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        outbox=outbox,
        audit=audit,
        now=now,
        record_id=SIGN_OFF_RECORD_ID,
    )
    return bar


def test_a_live_signal_is_re_evaluated_at_the_bar_cadence(audit, outbox):
    """Healthy evidence, cadence elapsed: one re-evaluate entry, no recommendation."""
    bar = _armed_signal(audit, outbox)
    later = NOW + timedelta(seconds=CADENCE + 1)
    verdict = run_re_evaluation(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        decision=passing_fresh_evaluation(),
        now=later,
        audit=audit,
    )
    assert verdict.status is CadenceStatus.EVALUATED
    assert verdict.evaluated and not verdict.degraded
    assert verdict.recommendation == "" and not verdict.recommends_disarm
    assert len(verdict.audit_entry_ids) == 1

    history = audit.replay()
    assert len(history.re_evaluations) == 1
    assert history.re_evaluations[0]["cadence_seconds"] == CADENCE
    assert history.re_evaluations[0]["degraded"] is False


def test_fixture_decay_emits_degraded_live_signal_and_a_recommendation(audit, outbox):
    """GATE-9's acceptance check: the named token, the recommendation, no action."""
    bar = _armed_signal(audit, outbox)
    later = NOW + timedelta(seconds=CADENCE + 1)
    verdict = run_re_evaluation(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        decision=blocked_fresh_evaluation(),
        now=later,
        audit=audit,
    )
    assert verdict.status is CadenceStatus.EVALUATED
    assert verdict.degraded and verdict.recommends_disarm
    assert "Owner" in verdict.recommendation
    assert len(verdict.audit_entry_ids) == 2, "re-evaluate + the recommendation"

    history = audit.replay()
    assert history.re_evaluations[0]["degraded"] is True
    assert history.re_evaluations[0]["outcome"] == Outcome.BLOCK.value
    assert len(history.disarms) == 1
    assert str(history.disarms[0]["reason"]).startswith(DEGRADED_LIVE_SIGNAL)
    assert history.disarms[0]["recommended_by"] == GATE_ACTOR
    assert str(history.disarms[0]["record_id"]) == SIGN_OFF_RECORD_ID


def test_a_recommendation_never_disarms_anything(audit, outbox):
    """The negative direction, asserted as directly as the positive one.

    GATE-9 says the gate recommends and Owner decides. If emitting the
    recommendation also cleared the live state, the gate would be executing
    removals on live money with nobody's authority but its own — so this is the
    assertion that matters most in the whole file.
    """
    bar = _armed_signal(audit, outbox)
    run_re_evaluation(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        decision=blocked_fresh_evaluation(),
        now=NOW + timedelta(seconds=CADENCE + 1),
        audit=audit,
    )
    state = resolve_live_state(_history(audit), SIGNAL, now=NOW + timedelta(seconds=CADENCE + 1))
    assert state.stage is SignOffStage.ARMED, "the gate recommended; it did not disarm"
    assert state.live
    assert len(state.disarm_recommendations) == 1

    # Only Owner's own recorded decision removes the signal.
    audit.append(
        DisarmEntry(
            signal=SIGNAL,
            record_id=SIGN_OFF_RECORD_ID,
            reason="owner: removing per the gate's recommendation",
            recommended_by="owner",
        ),
        entry_id="disarm:owner",
        recorded_at=NOW + timedelta(seconds=CADENCE + 120),
    )
    disarmed = resolve_live_state(
        audit.replay(), SIGNAL, now=NOW + timedelta(seconds=CADENCE + 120)
    )
    assert disarmed.stage is SignOffStage.DISARMED
    assert not disarmed.live

    # Worth stating explicitly, because it is the trap: slice S2's
    # ``ReplayedHistory.armed_signals`` subtracts *every* disarm entry,
    # recommendation included, so it drops the signal the moment the gate
    # recommends removal. That is precisely why the live state is resolved by
    # ``resolve_live_state`` rather than read off the S2 bucket helper.
    history = audit.replay()
    assert str(SIGNAL) not in history.armed_signals
    assert disarmed.stage is SignOffStage.DISARMED, "…but only Owner's entry put it there"


def test_an_unbound_cadence_fails_closed_and_writes_nothing(audit, outbox):
    """NFR-3: no default ticking. An unbound cadence is not a slow cadence."""
    _armed_signal(audit, outbox, cadence=3600)
    unbound = _bar(re_evaluation_cadence_seconds=None)
    before = len(audit.replay().entries)

    verdict = run_re_evaluation(
        signal=SIGNAL,
        bar=unbound,
        history=_history(audit),
        decision=blocked_fresh_evaluation(),
        now=NOW + timedelta(days=30),
        audit=audit,
    )
    assert verdict.status is CadenceStatus.CADENCE_UNBOUND
    assert verdict.fails_closed and not verdict.due
    assert verdict.decision.reason is BlockReason.CADENCE_UNBOUND
    assert verdict.audit_entry_ids == ()
    assert verdict.recommendation == "", "an undefined cadence cannot have degraded"
    assert len(audit.replay().entries) == before, "the refusal wrote nothing"


def test_re_evaluation_is_not_due_before_the_cadence_elapses(audit, outbox):
    bar = _armed_signal(audit, outbox)
    history = audit.replay()
    assert next_due_at(history, SIGNAL, cadence_seconds=CADENCE) == NOW + timedelta(seconds=CADENCE)

    verdict = run_re_evaluation(
        signal=SIGNAL,
        bar=bar,
        history=history,
        decision=blocked_fresh_evaluation(),
        now=NOW + timedelta(seconds=CADENCE - 1),
        audit=audit,
    )
    assert verdict.status is CadenceStatus.NOT_DUE
    assert verdict.next_due == NOW + timedelta(seconds=CADENCE)
    assert verdict.audit_entry_ids == ()


def test_a_signal_that_is_not_live_is_never_re_evaluated(audit, outbox):
    """The obligation belongs to live signals only; the rest write nothing."""
    bar = _bar()
    before = len(_history(audit).entries)
    verdict = run_re_evaluation(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        decision=passing_fresh_evaluation(),
        now=NOW + timedelta(days=30),
        audit=audit,
    )
    assert verdict.status is CadenceStatus.NOT_LIVE
    assert verdict.decision.reason is BlockReason.LIVE_SIGNAL_NOT_ARMED
    assert len(_history(audit).entries) == before


def test_the_cadence_phase_advances_from_the_record_not_the_caller(audit, outbox):
    """A second call right after a re-evaluation is not due again.

    The schedule comes from the store, so a caller that re-drives the engine
    cannot turn "every hour" into "every call".
    """
    bar = _armed_signal(audit, outbox)
    first = NOW + timedelta(seconds=CADENCE + 1)
    run_re_evaluation(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        decision=passing_fresh_evaluation(),
        now=first,
        audit=audit,
    )
    immediately_after = run_re_evaluation(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        decision=blocked_fresh_evaluation(),
        now=first + timedelta(seconds=1),
        audit=audit,
    )
    assert immediately_after.status is CadenceStatus.NOT_DUE
    assert immediately_after.next_due == first + timedelta(seconds=CADENCE)


# ---------------------------------------------------------------------------
# NFR-4 capstone — the whole decision, from the audit store alone
# ---------------------------------------------------------------------------


def _paper_pass(audit, *, window, trades, stats, now=NOW) -> GateDecision:
    """Run the real dry-run evaluator and record its verdict."""
    registry = BarRegistry()
    bar = make_bar(
        temporal=TEMPORAL,
        status=BarStatus.ACTIVE,
        ratified_by="owner",
        ratified_at=datetime(2026, 10, 1, tzinfo=UTC),
    )
    registry.restore(bar)
    evaluator = DryRunEvaluator(registry)
    evaluator.register_signal(SIGNAL, trades, stats)
    result = evaluator.evaluate_signal(SIGNAL, window=window, now=now)
    audit.append(
        EvaluateEntry(
            signal=SIGNAL,
            outcome=result.decision.outcome,
            reason=result.decision.reason,
            bar_version=result.decision.bar_version,
            detail=result.decision.detail,
            recommendation=result.decision.recommendation,
        ),
        entry_id="capstone:evaluate",
        recorded_at=now,
    )
    return result.decision


def test_the_whole_decision_is_reconstructable_from_the_store_alone(
    audit, outbox, holdout_window, ledger_trades, good_stats
):
    """paper evaluate → nominate → demo → sign-off → arm → re-evaluate → recommend.

    Every transition below is rebuilt from ``audit.replay()`` — no live objects,
    no re-derivation, no memory of the calls that made it. That is NFR-4's
    capstone, and the bar registry is rehydrated through slice S1's
    ``restore()`` seam rather than by reaching into the registry's internals.
    """
    decision = _paper_pass(audit, window=holdout_window, trades=ledger_trades, stats=good_stats)
    assert decision.outcome is Outcome.PASS

    cycle = run_demo_cycle(
        decision=decision,
        bar=_bar(),
        outbox=outbox,
        now=NOW,
        record_id="nom-sig-1",
        evidence=demo_evidence(),
        audit=audit,
        entry_prefix="capstone",
    )
    assert cycle.sign_off_reachable
    verdict = cycle.verdict
    assert verdict is not None and verdict.reason is DemoFloorReason.SUFFICIENT

    bar = _bar()
    review = ava_review(
        signal=SIGNAL, bar=bar, demo_verdict=verdict, decision=AvaDecision.ARM, now=NOW
    )
    assert review.advanced
    record_sign_off(
        audit=audit,
        signal=SIGNAL,
        bar=bar,
        review=review,
        history=_history(audit),
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )
    authorize_arming(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        outbox=outbox,
        audit=audit,
        now=NOW,
        record_id=SIGN_OFF_RECORD_ID,
    )

    decay = NOW + timedelta(seconds=CADENCE + 1)
    gate9 = run_re_evaluation(
        signal=SIGNAL,
        bar=bar,
        history=_history(audit),
        decision=blocked_fresh_evaluation(),
        now=decay,
        audit=audit,
        entry_prefix="capstone",
    )
    assert gate9.recommends_disarm

    # ---- everything below is rebuilt from the store alone ----
    history = audit.replay()
    assert history.entry_type_counts() == {
        "evaluate": 1,
        "block": 0,
        "nominate": 1,
        "arm": 1,
        "disarm": 1,
        "sign-off": 1,
        "re-evaluate": 1,
    }
    assert [entry.entry_type.value for entry in history.entries] == [
        "evaluate",
        "nominate",
        "sign-off",
        "arm",
        "re-evaluate",
        "disarm",
    ]
    assert str(history.sign_offs[0]["record_id"]) == SIGN_OFF_RECORD_ID
    assert str(history.sign_offs[0]["signed_by"]) == "owner"
    assert str(history.nominations[0]["outbox_record_id"]) == "nom-sig-1"
    assert history.final_outcome_for(SIGNAL) is Outcome.PASS

    state = resolve_live_state(history, SIGNAL, now=decay)
    assert state.stage is SignOffStage.ARMED
    assert state.live, "the record says armed, unexpired, and not disarmed by Owner"
    assert len(state.disarm_recommendations) == 1
    assert str(state.disarm_recommendations[0]["reason"]).startswith(DEGRADED_LIVE_SIGNAL)
    # S2's bucket helper says "not live" here, and it is wrong to read that as
    # fact: it subtracts *every* disarm entry, the gate's own recommendation
    # included. ``resolve_live_state`` is the authority on live state, and it
    # says the signal is armed, unexpired, and disarmed by nobody.
    assert history.armed_signals == frozenset()
    assert state.live

    restored = restore_bar_registry([make_bar(temporal=TEMPORAL, status=BarStatus.ACTIVE,
                                              ratified_by="owner",
                                              ratified_at=datetime(2026, 10, 1, tzinfo=UTC))],
                                    BarRegistry())
    assert len(restored) == 1
    assert restored[0].is_active


def test_the_negative_case_is_reconstructable_from_the_store_alone(audit, outbox, holdout_window):
    """NFR-4's negative half: a blocked signal leaves a trail and no live state."""
    empty_stats = None
    decision = _paper_pass(audit, window=holdout_window, trades=[], stats=empty_stats)
    assert decision.outcome is Outcome.BLOCK

    cycle = run_demo_cycle(
        decision=decision,
        bar=_bar(),
        outbox=outbox,
        now=NOW,
        record_id="nom-blocked",
        evidence=None,
        audit=audit,
        entry_prefix="negative",
    )
    assert not cycle.sign_off_reachable
    assert not cycle.nomination.nominated

    history = audit.replay()
    assert history.entry_type_counts()["evaluate"] == 1
    assert history.entry_type_counts()["sign-off"] == 0
    assert history.entry_type_counts()["arm"] == 0
    assert history.final_outcome_for(SIGNAL) is Outcome.BLOCK
    assert history.armed_signals == frozenset()

    state = resolve_live_state(history, SIGNAL, now=NOW)
    assert not state.live
    assert state.reason is BlockReason.SIGN_OFF_NOT_RECORDED
    assert not outbox.path.exists() or outbox.demo_nominations() == ()


def test_a_corrupt_store_still_fails_closed_on_replay(audit, outbox, holdout_window):
    """NFR-4: the store being unusable is detectable, not a partial read."""
    _paper_pass(audit, window=holdout_window, trades=[], stats=None)
    raw = audit.path.read_bytes()
    audit.path.write_bytes(raw[:-12])  # drop the trailing newline: a partial last entry

    with pytest.raises(AuditStoreError, match="truncated"):
        audit.replay()
    assert audit.health().fails_closed


# ---------------------------------------------------------------------------
# GATE-7 — slice 4 added no write surface
# ---------------------------------------------------------------------------


def test_slice_4_added_no_write_surface():
    """Both new modules are write-free; the allowlist is still the S2/S3 pair."""
    assert ALLOWED_WRITE_MODULES == {"audit.py", "outbox.py"}
    package = pathlib.Path(pkg_init).resolve().parent
    assert scan_write_violations(package) == []
    for module in ("signoff.py", "cadence.py"):
        source = (package / module).read_text()
        assert "import shutil" not in source and "import tempfile" not in source


# ---------------------------------------------------------------------------
# Carry-forwards from Rin's slice-3 review
# ---------------------------------------------------------------------------


def test_low_3_the_package_import_block_is_sorted():
    """LOW-3: the I001 finding slice S3 introduced, cleared by the slice that owns it."""
    tree = ast.parse(pathlib.Path(pkg_init).read_text())
    modules = [
        node.module
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(".")
    ]
    assert modules == sorted(modules), f"import block is not sorted: {modules}"


def test_low_4_the_outbox_missing_key_refusal_is_tested():
    """LOW-4: the refusal at outbox.py:203 has a test of its own.

    The behaviour itself is asserted in ``test_demo_stage.py`` next to the other
    closed-world decode checks; this pins that it stays pinned — deleting the
    test would fail here rather than silently reducing coverage.
    """
    from tests.unit.cabal_gate import test_demo_stage

    source = pathlib.Path(test_demo_stage.__file__).read_text()
    assert "test_outbox_record_missing_a_key_is_refused" in source
