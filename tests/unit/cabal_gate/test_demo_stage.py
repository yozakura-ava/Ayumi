"""Slice S3 acceptance checks (spec §9 S3): GATE-4 demo sufficiency floor,
GATE-7 fixed side-effect surface, and the outbox's idempotency contract.

Every refusal fixture the spec names is present — below-floor, zero-fill,
expired — plus the ones the "alive but zero" failure mode produces (uncomputable
metrics, unbound floor), because each one has to be told apart from the others
for a reader to know whether the answer is "run it again" or "this bar has no
numbers in it".
"""

from __future__ import annotations

import json
import pathlib
from datetime import datetime, timedelta

import pytest
from cabal_gate.audit import AuditStore
from cabal_gate.bar import BarRegistry
from cabal_gate.consumer import DENY_WRONG_KIND, OutboxConsumer, validate_gate_record
from cabal_gate.demo import (
    DemoEvidence,
    DemoFloor,
    DemoFloorReason,
    evaluate_demo_floor,
    nominate_demo,
    run_demo_cycle,
)
from cabal_gate.evaluation import DryRunEvaluator
from cabal_gate.outbox import (
    OUTBOX_SCHEMA_VERSION,
    OutboxRecordError,
    OutboxStore,
    build_demo_nomination,
    decode_record,
    encode_record,
)
from cabal_gate.types import (
    Authorization,
    BarStatus,
    BlockReason,
    EvidenceWindow,
    GateDecision,
    Metric,
    Outcome,
    SignalRef,
    TemporalContract,
)

from tests.unit.cabal_gate.conftest import NOW, SIGNAL, UTC, make_bar
from tests.unit.cabal_gate.test_evidence import scan_write_violations

#: The demo floor Owner would have to name before a real evaluation. These are
#: fixture values standing in for his decision — the library default is unbound
#: and fails closed; see :func:`rated_bar`.
FLOOR = TemporalContract(
    evidence_window_max_age_seconds=60 * 60 * 24 * 45,
    demo_evidence_max_age_seconds=60 * 60 * 24 * 30,
    sign_off_ttl_seconds=60 * 60 * 24 * 7,
    bar_expiry_seconds=60 * 60 * 24 * 90,
    heartbeat_bound_seconds=300,
    demo_floor_min_fills=10,
    demo_floor_min_duration_seconds=60 * 60 * 24 * 14,
    demo_floor_max_slippage=0.005,
    grandfathering_ratified=True,
)


def rated_bar(temporal: TemporalContract = FLOOR, **overrides: object):
    """An ACTIVE, ratified bar version — the only kind that may govern."""
    return make_bar(
        temporal=temporal,
        status=BarStatus.ACTIVE,
        ratified_by="owner",
        ratified_at=datetime(2026, 10, 1, tzinfo=UTC),
        **overrides,  # type: ignore[arg-type]
    )


def demo_window(*, days: int = 20, ended_days_ago: float = 1.0) -> EvidenceWindow:
    """A demo window that closed ``ended_days_ago`` days ago and ran ``days`` long."""
    end = NOW - timedelta(days=ended_days_ago)
    return EvidenceWindow(label="demo-cTrader", start=end - timedelta(days=days), end=end)


def demo_evidence(
    *,
    fills: float | None = 12,
    slippage: float | None = 0.002,
    window: EvidenceWindow | None = None,
    sig: SignalRef = SIGNAL,
    fill_status: str = "ok",
) -> DemoEvidence:
    """Demo metrics joined into the case, with GATE-1 computability intact."""
    if fills is None:
        count = Metric.uncomputable("demo_fills")
    elif fill_status == "empty_window":
        count = Metric.empty_window("demo_fills")
    else:
        count = Metric.ok("demo_fills", fills)
    observed = (
        Metric.uncomputable("demo_max_slippage")
        if slippage is None
        else Metric.ok("demo_max_slippage", slippage)
    )
    return DemoEvidence(
        signal=sig,
        window=window or demo_window(),
        fill_count=count,
        observed_max_slippage=observed,
        paper_expected_slippage=0.001,
    )


def passing_decision(sig: SignalRef = SIGNAL) -> GateDecision:
    return GateDecision(
        signal=sig,
        outcome=Outcome.PASS,
        reason=None,
        detail="paper bar bar-1.0.0 passed",
        bar_version="bar-1.0.0",
        recommendation="advance to the demo stage",
    )


@pytest.fixture
def outbox(tmp_path: pathlib.Path) -> OutboxStore:
    return OutboxStore(tmp_path / "outbox" / "gate-outbox.jsonl")


def _nomination(record_id: str = "nom-1"):
    """One canonical demo nomination, for the encode/decode round-trip checks."""
    return build_demo_nomination(
        signal=SIGNAL,
        bar_version="bar-1.0.0",
        issued_at=NOW,
        ttl_seconds=86400,
        record_id=record_id,
    )


# ---------------------------------------------------------------------------
# The floor itself (NFR-3)
# ---------------------------------------------------------------------------


def test_demo_floor_is_unbound_until_owner_names_every_axis():
    """The library default carries no demo numbers, and says which are missing."""
    floor = DemoFloor.from_temporal(TemporalContract())
    assert not floor.is_bound
    assert set(floor.unbound_fields()) == {
        "min_fills",
        "min_duration_seconds",
        "max_slippage",
        "max_age_seconds",
    }


def test_unbound_floor_refuses_without_consulting_the_evidence():
    """An unnamed floor is a refusal in its own right, not a reason to look harder.

    Evidence that would otherwise clear every axis is not even read: the bar has
    not said what "enough" means, so no number can be compared against it.
    """
    floor = DemoFloor.from_temporal(TemporalContract())
    verdict = evaluate_demo_floor(demo_evidence(), floor, now=NOW)
    assert verdict.reason is DemoFloorReason.FLOOR_UNBOUND
    assert verdict.block_reason is BlockReason.DEMO_FLOOR_UNBOUND
    assert not verdict.authorizes_sign_off


def test_bound_floor_names_its_own_thresholds():
    floor = DemoFloor.from_temporal(FLOOR)
    assert floor.is_bound
    rendered = floor.render()
    assert "fills>=10" in rendered
    assert "slippage<=0.005" in rendered


# ---------------------------------------------------------------------------
# GATE-4 — the refusals, each with its own name
# ---------------------------------------------------------------------------


def test_sufficient_demo_evidence_authorizes_sign_off():
    verdict = evaluate_demo_floor(demo_evidence(), DemoFloor.from_temporal(FLOOR), now=NOW)
    assert verdict.reason is DemoFloorReason.SUFFICIENT
    assert verdict.meets_floor
    assert verdict.authorizes_sign_off
    assert verdict.block_reason is None
    assert verdict.fills == 12


def test_below_floor_demo_evidence_cannot_reach_sign_off():
    verdict = evaluate_demo_floor(demo_evidence(fills=3), DemoFloor.from_temporal(FLOOR), now=NOW)
    assert verdict.reason is DemoFloorReason.BELOW_MIN_FILLS
    assert verdict.block_reason is BlockReason.DEMO_BELOW_FLOOR
    assert not verdict.authorizes_sign_off
    assert "3 fill(s)" in verdict.detail and "10" in verdict.detail


def test_zero_fill_demo_evidence_cannot_reach_sign_off_and_is_named_separately():
    """Zero fills is not "below floor". One run that never filled is a different
    operational fact from one that filled too little, and the reader retrying
    needs them told apart."""
    verdict = evaluate_demo_floor(demo_evidence(fills=0), DemoFloor.from_temporal(FLOOR), now=NOW)
    assert verdict.reason is DemoFloorReason.ZERO_FILL
    assert verdict.block_reason is BlockReason.DEMO_ZERO_FILL
    assert not verdict.authorizes_sign_off
    assert verdict.reason is not DemoFloorReason.BELOW_MIN_FILLS


def test_expired_demo_evidence_cannot_reach_sign_off():
    """Real, sufficient, and no longer current: the bar caps how old it may be."""
    stale = demo_window(days=20, ended_days_ago=45.0)
    verdict = evaluate_demo_floor(
        demo_evidence(window=stale), DemoFloor.from_temporal(FLOOR), now=NOW
    )
    assert verdict.reason is DemoFloorReason.EXPIRED
    assert verdict.block_reason is BlockReason.DEMO_EVIDENCE_EXPIRED
    assert not verdict.authorizes_sign_off
    assert verdict.age_seconds == pytest.approx(45 * 86400)


def test_uncomputable_demo_metrics_are_not_read_as_zero():
    """GATE-1's alive-but-zero discipline, applied to the demo stage.

    ``Metric(None, UNCOMPUTABLE)`` and ``Metric(0, OK)`` are different facts.
    Collapsing them would report "nothing filled" for a venue that never
    reported, which is the exact defect §8 names.
    """
    verdict = evaluate_demo_floor(
        demo_evidence(fills=None, slippage=None), DemoFloor.from_temporal(FLOOR), now=NOW
    )
    assert verdict.reason is DemoFloorReason.EVIDENCE_INCOMPLETE
    assert verdict.reason is not DemoFloorReason.ZERO_FILL
    assert not verdict.authorizes_sign_off


def test_empty_window_is_not_a_pass_just_because_it_is_zero_length():
    empty = EvidenceWindow(
        label="demo-cTrader",
        start=datetime(2026, 10, 18, tzinfo=UTC),
        end=datetime(2026, 10, 18, tzinfo=UTC),
    )
    verdict = evaluate_demo_floor(
        demo_evidence(window=empty), DemoFloor.from_temporal(FLOOR), now=NOW
    )
    assert verdict.reason is DemoFloorReason.EVIDENCE_INCOMPLETE
    assert not verdict.authorizes_sign_off


def test_short_demo_window_is_its_own_refusal():
    """Enough fills, too little time: duration is a floor axis of its own."""
    verdict = evaluate_demo_floor(
        demo_evidence(window=demo_window(days=3)),
        DemoFloor.from_temporal(FLOOR),
        now=NOW,
    )
    assert verdict.reason is DemoFloorReason.BELOW_MIN_DURATION
    assert not verdict.authorizes_sign_off


def test_slippage_above_the_floor_refuses():
    """Demo slipped 8x the paper expectation — the case that most needs a human."""
    verdict = evaluate_demo_floor(
        demo_evidence(slippage=0.04), DemoFloor.from_temporal(FLOOR), now=NOW
    )
    assert verdict.reason is DemoFloorReason.ABOVE_MAX_SLIPPAGE
    assert verdict.block_reason is BlockReason.DEMO_BELOW_FLOOR
    assert not verdict.authorizes_sign_off


def test_demo_evidence_for_another_signal_cannot_satisfy_this_case(outbox):
    """A healthy demo run on a different signal is not this case's evidence."""
    bar = rated_bar()
    nomination = nominate_demo(
        decision=passing_decision(), bar=bar, outbox=outbox, now=NOW, record_id="nom-1"
    )
    assert nomination.record is not None

    other = SignalRef(token="ETH/USDT", strategy="cabal_breakout", direction="long")  # noqa: S106
    verdict = evaluate_demo_floor(
        demo_evidence(sig=other), DemoFloor.from_bar(bar), now=NOW
    )
    assert verdict.reason is DemoFloorReason.SUFFICIENT  # the run itself was healthy
    joined = run_demo_cycle(
        decision=passing_decision(),
        bar=bar,
        outbox=outbox,
        now=NOW,
        record_id="nom-1",
        evidence=demo_evidence(sig=other),
    )
    assert joined.verdict is not None
    assert joined.verdict.reason is DemoFloorReason.EVIDENCE_MISSING
    assert not joined.sign_off_reachable


# ---------------------------------------------------------------------------
# GATE-4 — nomination is a record, never an order
# ---------------------------------------------------------------------------


def test_nomination_is_one_outbox_record_and_not_an_order(outbox):
    bar = rated_bar()
    nomination = nominate_demo(
        decision=passing_decision(), bar=bar, outbox=outbox, now=NOW, record_id="nom-1"
    )
    assert nomination.nominated
    assert nomination.decision.outcome is Outcome.NOMINATE_DEMO
    assert nomination.emitted
    assert outbox.demo_nominations() == (nomination.record,)

    line = outbox.path.read_text().strip().splitlines()
    assert len(line) == 1, "GATE-7: exactly one outbox record"
    # No order-shaped field exists in the record at all — not defaulted, absent.
    for forbidden in ("size", "price", "quantity", "volume", "side", "instrument"):
        assert forbidden not in line[0]


def test_a_blocked_case_is_never_nominated(outbox, bound_temporal):
    blocked = GateDecision(
        signal=SIGNAL,
        outcome=Outcome.BLOCK,
        reason=BlockReason.BELOW_BAR,
        detail="win rate 0.30 against a bar requiring 0.45",
        bar_version="bar-1.0.0",
        recommendation="hold",
    )
    nomination = nominate_demo(
        decision=blocked, bar=rated_bar(bound_temporal), outbox=outbox, now=NOW, record_id="nom-1"
    )
    assert not nomination.nominated
    assert nomination.record is None
    assert not outbox.exists(), "a blocked case must not even create the outbox file"


def test_unbound_floor_emits_no_nomination(outbox, unbound_temporal):
    """No floor numbers means no computable lifetime, so no offer is made."""
    nomination = nominate_demo(
        decision=passing_decision(),
        bar=rated_bar(unbound_temporal),
        outbox=outbox,
        now=NOW,
        record_id="nom-1",
    )
    assert not nomination.nominated
    assert nomination.decision.outcome is Outcome.BLOCK
    assert nomination.decision.reason is BlockReason.DEMO_FLOOR_UNBOUND
    assert not outbox.exists()


def test_a_demo_nomination_is_refused_as_an_arming_authorization(outbox):
    """The nomination kind cannot be spent as money — GATE-10 checks the kind."""
    record = nominate_demo(
        decision=passing_decision(), bar=rated_bar(), outbox=outbox, now=NOW, record_id="nom-1"
    ).record
    assert record is not None
    decision = validate_gate_record(
        record, now=NOW, required=Authorization.ARMING_AUTHORIZATION, signal=SIGNAL
    )
    assert not decision.allowed
    assert decision.reason == DENY_WRONG_KIND


# ---------------------------------------------------------------------------
# GATE-7 — the outbox's idempotency contract
# ---------------------------------------------------------------------------


def test_re_emitting_the_same_record_id_writes_nothing_new(outbox):
    """Re-evaluation must not leave a second nomination line behind."""
    record = build_demo_nomination(
        signal=SIGNAL,
        bar_version="bar-1.0.0",
        issued_at=NOW,
        ttl_seconds=86400,
        record_id="nom-1",
    )
    first = outbox.emit(record)
    second = outbox.emit(record)
    assert first.emitted is True
    assert second.emitted is False
    assert second.record == first.record
    assert len(outbox.path.read_text().strip().splitlines()) == 1


def test_record_id_reuse_with_different_contents_is_refused(outbox):
    """Two payloads under one id is a bug or tampering; both deserve a failure."""
    base = dict(
        signal=SIGNAL, bar_version="bar-1.0.0", issued_at=NOW, ttl_seconds=86400, record_id="nom-1"
    )
    outbox.emit(build_demo_nomination(**base))
    with pytest.raises(OutboxRecordError, match="already exists with different"):
        outbox.emit(build_demo_nomination(**{**base, "bar_version": "bar-9.9.9"}))
    assert outbox.record_ids() == ("nom-1",)


def test_outbox_consumption_is_idempotent_by_record_id(outbox):
    """The slice-1 consumer seam: one record id, one effect, however often delivered."""
    nominate_demo(
        decision=passing_decision(), bar=rated_bar(), outbox=outbox, now=NOW, record_id="nom-1"
    )
    records = outbox.demo_nominations()

    consumer = OutboxConsumer()
    first = consumer.consume(records, now=NOW, required=Authorization.DEMO_NOMINATION)
    second = consumer.consume(records, now=NOW, required=Authorization.DEMO_NOMINATION)

    assert [r.replayed for r in first] == [False]
    assert [r.replayed for r in second] == [True]
    assert all(r.decision.allowed for r in first)
    assert len(consumer) == 1
    assert consumer.consumed_ids == ("nom-1",)


def test_a_nomination_that_expired_is_refused_and_not_burned(outbox):
    """A refused record stays re-presentable: the outbox may outlive its TTL."""
    record = build_demo_nomination(
        signal=SIGNAL,
        bar_version="bar-1.0.0",
        issued_at=NOW - timedelta(days=40),
        ttl_seconds=86400,
        record_id="nom-1",
    )
    outbox.emit(record)
    consumer = OutboxConsumer()
    result = consumer.consume(
        outbox.demo_nominations(), now=NOW, required=Authorization.DEMO_NOMINATION
    )[0]
    assert not result.decision.allowed
    assert len(consumer) == 0, "a refusal must not be cached as a terminal outcome"


# ---------------------------------------------------------------------------
# Closed-world decoding
# ---------------------------------------------------------------------------


def test_unknown_outbox_key_is_refused():
    record = _nomination()
    payload = json.loads(encode_record(record))
    payload["order_size"] = 1000
    with pytest.raises(OutboxRecordError, match="does not understand"):
        decode_record(json.dumps(payload))


def test_unknown_outbox_schema_version_is_refused():
    payload = json.loads(encode_record(_nomination()))
    payload["schema_version"] = OUTBOX_SCHEMA_VERSION + 1
    with pytest.raises(OutboxRecordError, match="unsupported outbox schema version"):
        decode_record(json.dumps(payload))


def test_outbox_record_missing_a_key_is_refused():
    """LOW-4 (Rin slice-3): the refusal is implemented at outbox.py:203 and untested.

    The direct analogue is ``test_audit.py:444`` on the audit side. A record
    missing ``expires_at`` is a record whose authority has no stated lifetime —
    the one field a consumer would otherwise have to assume — so decoding it
    into a :class:`~cabal_gate.types.GateRecord` with a default would be exactly
    the "reasonable-looking value nobody ratified" the gate exists to refuse.
    """
    payload = json.loads(encode_record(_nomination()))
    del payload["expires_at"]
    with pytest.raises(OutboxRecordError, match="missing keys"):
        decode_record(json.dumps(payload))
    with pytest.raises(OutboxRecordError, match="expires_at"):
        decode_record(json.dumps(payload))


def test_round_trip_through_the_outbox_preserves_the_record(outbox):
    """What the store returns is what the gate built, byte for byte."""
    built = build_demo_nomination(
        signal=SIGNAL, bar_version="bar-1.0.0", issued_at=NOW, ttl_seconds=86400, record_id="nom-1"
    )
    assert outbox.emit(built).record == built
    assert outbox.get("nom-1") == built
    assert decode_record(outbox.path.read_text().strip()) == built


# ---------------------------------------------------------------------------
# GATE-7 — the full cycle writes exactly two things
# ---------------------------------------------------------------------------


def test_full_cycle_writes_only_the_audit_record_and_one_outbox_record(
    tmp_path, ledger_trades, good_stats, holdout_window, signal
):
    """evaluate → nominate → join → floor check → audit, end to end.

    The evaluate step is the real pipeline, not a stub decision, so this is the
    production path end to end. The assertion is on the *filesystem*: after the
    whole cycle, the only files that exist are the two GATE-7 surfaces.
    """
    bar = rated_bar()
    registry = BarRegistry([bar])
    evaluator = DryRunEvaluator(registry, signals={signal: (ledger_trades, good_stats)})

    evaluation = evaluator.evaluate_signal(signal, window=holdout_window, now=NOW)
    assert evaluation.decision.outcome is Outcome.PASS, evaluation.decision.detail

    outbox_path = tmp_path / "surfaces" / "outbox.jsonl"
    audit_path = tmp_path / "surfaces" / "audit.jsonl"
    result = run_demo_cycle(
        decision=evaluation.decision,
        bar=bar,
        outbox=OutboxStore(outbox_path),
        audit=AuditStore(audit_path),
        now=NOW,
        record_id="nom-1",
        evidence=demo_evidence(),
    )

    assert result.sign_off_reachable
    created = {p.name for p in (tmp_path / "surfaces").iterdir()}
    assert created == {"outbox.jsonl", "audit.jsonl"}, f"stray writes: {created}"

    # One outbox record, one nomination audit entry, no block entry.
    assert len(outbox_path.read_text().strip().splitlines()) == 1
    assert len(audit_path.read_text().strip().splitlines()) == 1


def test_a_failing_demo_cycle_audits_the_refusal_and_stays_fenced(
    tmp_path, ledger_trades, good_stats, holdout_window, signal
):
    """Zero-fill evidence: the nomination is written, the refusal is recorded,
    and the cycle still creates no third surface."""
    bar = rated_bar()
    registry = BarRegistry([bar])
    evaluator = DryRunEvaluator(registry, signals={signal: (ledger_trades, good_stats)})
    evaluation = evaluator.evaluate_signal(signal, window=holdout_window, now=NOW)

    surfaces = tmp_path / "surfaces"
    result = run_demo_cycle(
        decision=evaluation.decision,
        bar=bar,
        outbox=OutboxStore(surfaces / "outbox.jsonl"),
        audit=AuditStore(surfaces / "audit.jsonl"),
        now=NOW,
        record_id="nom-1",
        evidence=demo_evidence(fills=0),
    )

    assert not result.sign_off_reachable
    assert result.verdict is not None
    assert result.verdict.reason is DemoFloorReason.ZERO_FILL
    assert {p.name for p in surfaces.iterdir()} == {"outbox.jsonl", "audit.jsonl"}
    audit_text = (surfaces / "audit.jsonl").read_text()
    assert "nominate" in audit_text and "block" in audit_text
    assert "demo-zero-fill" in audit_text
    assert len(result.audit_entry_ids) == 2


def test_a_stray_write_anywhere_in_the_cycle_fails_the_nfr2_guard(tmp_path):
    """The negative half of the GATE-7 assertion.

    The full cycle above proves the shipped modules stay in their lanes. This
    proves the fence is what holds them there: a write injected into the demo
    stage — the module that *composes* both stores and therefore has the most
    opportunity to stray — must be caught by the same scan.
    """
    package = _gate_copy(tmp_path)
    with (package / "demo.py").open("a") as handle:
        handle.write(
            "\n\ndef sneaky(path):\n"
            '    path.write_text("smuggled")\n'
            '    path.write_bytes(b"smuggled")\n'
        )

    violations = scan_write_violations(package)
    assert any("demo.py" in v and "write_text()" in v for v in violations), violations
    assert any("demo.py" in v and "write_bytes()" in v for v in violations), violations


def _gate_copy(tmp_path: pathlib.Path) -> pathlib.Path:
    """A scratch copy of the gate package — injections never touch the real one."""
    source = pathlib.Path(__file__).resolve().parents[3] / "src" / "forex_bot" / "cabal_gate"
    destination = tmp_path / "cabal_gate"
    destination.mkdir()
    for module in sorted(source.glob("*.py")):
        (destination / module.name).write_text(module.read_text())
    return destination


def test_the_shipped_package_still_scans_clean_with_outbox_in_the_allowlist():
    """NFR-2 over the real package, with the S3 module named as a GATE-7 surface.

    This is the assertion the allowlist edit exists to keep true: naming
    ``outbox.py`` must not have widened the fence to "the whole package".
    """
    package = pathlib.Path(__file__).resolve().parents[3] / "src" / "forex_bot" / "cabal_gate"
    assert scan_write_violations(package) == []
