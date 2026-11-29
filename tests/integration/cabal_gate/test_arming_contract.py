"""GATE-10 acceptance check (spec §9): integration test for the consumer
contract at the execution-modules boundary.

Two obligations are verified here:

* the arming path **refuses** to arm a live crypto signal without a valid,
  unexpired gate record of the right authorization kind; and
* outbox consumption is **idempotent**.

This is the test that makes the spec's S1 success condition checkable — without
it, "no unsigned path to money" is an assumption rather than a property.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from adapters.ctrader.execution_permission import ExecutionPermissionPolicy
from cabal_gate.consumer import (
    ALLOW,
    DENY_EXPIRED,
    DENY_NO_RECORD,
    DENY_NOT_RATIFIED,
    DENY_WRONG_KIND,
    OutboxConsumer,
    validate_gate_record,
)
from cabal_gate.types import Authorization, GateRecord, SignalRef

UTC = timezone.utc
NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)
SIGNAL = SignalRef(token="BTC/USDT", strategy="cabal_breakout", direction="long")  # noqa: S106


def _record(**overrides) -> GateRecord:
    base = GateRecord(
        record_id="rec-1",
        signal=SIGNAL,
        bar_version="bar-1.0.0",
        authorization=Authorization.ARMING_AUTHORIZATION,
        issued_at=NOW - timedelta(hours=1),
        expires_at=NOW + timedelta(hours=1),
        ratified=True,
    )
    return replace(base, **overrides)


# ---------------------------------------------------------------------------
# Refusal
# ---------------------------------------------------------------------------


def test_no_record_is_refused():
    decision = validate_gate_record(None, now=NOW, required=Authorization.ARMING_AUTHORIZATION)
    assert decision.allowed is False
    assert decision.reason == DENY_NO_RECORD


def test_expired_record_is_refused():
    decision = validate_gate_record(
        _record(), now=NOW + timedelta(hours=2), required=Authorization.ARMING_AUTHORIZATION
    )
    assert decision.allowed is False
    assert decision.reason == DENY_EXPIRED


def test_record_expiring_exactly_now_is_refused():
    """Expiry is half-open: now == expires_at is already expired."""
    record = _record(expires_at=NOW)
    decision = validate_gate_record(record, now=NOW, required=Authorization.ARMING_AUTHORIZATION)
    assert decision.allowed is False
    assert decision.reason == DENY_EXPIRED


def test_unratified_record_is_refused():
    """Owner's sign-off is per-signal; without it there is no authorization."""
    decision = validate_gate_record(_record(ratified=False), now=NOW, required=Authorization.ARMING_AUTHORIZATION)
    assert decision.allowed is False
    assert decision.reason == DENY_NOT_RATIFIED


def test_demo_nomination_does_not_authorize_arming():
    """A demo nomination is an outbox record, not an arming authorization."""
    record = _record(authorization=Authorization.DEMO_NOMINATION)
    decision = validate_gate_record(record, now=NOW, required=Authorization.ARMING_AUTHORIZATION)
    assert decision.allowed is False
    assert decision.reason == DENY_WRONG_KIND


def test_a_record_for_another_signal_does_not_authorize_this_one():
    other = SignalRef(token="ETH/USDT", strategy="cabal_breakout", direction="short")  # noqa: S106
    decision = validate_gate_record(
        _record(signal=other), now=NOW, required=Authorization.ARMING_AUTHORIZATION, signal=SIGNAL
    )
    assert decision.allowed is False
    assert decision.reason == "gate:signal-mismatch"


def test_valid_record_is_allowed():
    decision = validate_gate_record(_record(), now=NOW, required=Authorization.ARMING_AUTHORIZATION)
    assert decision.allowed is True
    assert decision.reason == ALLOW


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_consuming_the_same_record_twice_yields_one_effect():
    consumer = OutboxConsumer()
    record = _record()

    first = consumer.consume([record], now=NOW)
    second = consumer.consume([record], now=NOW)

    assert len(consumer) == 1
    assert first[0].decision.allowed is True
    assert first[0].replayed is False
    assert second[0].replayed is True
    assert second[0].decision.allowed is True


def test_replay_within_a_single_batch_is_idempotent():
    consumer = OutboxConsumer()
    record = _record()
    results = consumer.consume([record, record, record], now=NOW)
    assert [r.replayed for r in results] == [False, True, True]
    assert len(consumer) == 1


def test_distinct_records_are_each_consumed_once():
    consumer = OutboxConsumer()
    records = [_record(record_id=f"rec-{i}") for i in range(3)]
    consumer.consume(records, now=NOW)
    assert len(consumer) == 3
    assert consumer.has_consumed("rec-1") is True
    assert consumer.has_consumed("rec-99") is False


def test_a_refused_record_is_not_cached_as_terminal():
    """A record refused for lack of sign-off may be re-presented once signed."""
    consumer = OutboxConsumer()
    unsigned = _record(ratified=False)

    first = consumer.consume([unsigned], now=NOW)
    assert first[0].decision.allowed is False
    assert consumer.has_consumed("rec-1") is False

    signed = replace(unsigned, ratified=True)
    second = consumer.consume([signed], now=NOW)
    assert second[0].decision.allowed is True
    assert len(consumer) == 1


def test_arming_authorizations_filters_out_non_arming_records():
    consumer = OutboxConsumer()
    records = [
        _record(record_id="demo", authorization=Authorization.DEMO_NOMINATION),
        _record(record_id="arm"),
    ]
    results = consumer.arming_authorizations(records, now=NOW)
    assert [r.record.record_id for r in results] == ["arm"]


# ---------------------------------------------------------------------------
# Execution-modules boundary (integration)
# ---------------------------------------------------------------------------


def test_arming_path_refuses_without_a_configured_gate_check():
    """Default posture: no gate wired in means no arming."""
    policy = ExecutionPermissionPolicy(kill_switch=None)
    allowed, reason = policy.can_arm_crypto_signal()
    assert allowed is False
    assert "not_configured" in reason


def test_arming_path_refuses_when_the_gate_record_is_invalid():
    policy = ExecutionPermissionPolicy(kill_switch=None)

    def gate_check(op_name: str):
        decision = validate_gate_record(None, now=NOW, required=Authorization.ARMING_AUTHORIZATION)
        return (decision.allowed, decision.reason)

    policy = ExecutionPermissionPolicy(kill_switch=None, crypto_gate_check=gate_check)
    allowed, reason = policy.can_arm_crypto_signal()
    assert allowed is False
    assert DENY_NO_RECORD in reason


def test_arming_path_allows_only_with_a_valid_record():
    def gate_check(op_name: str):
        decision = validate_gate_record(_record(), now=NOW, required=Authorization.ARMING_AUTHORIZATION)
        return (decision.allowed, decision.reason)

    policy = ExecutionPermissionPolicy(kill_switch=None, crypto_gate_check=gate_check)
    allowed, reason = policy.can_arm_crypto_signal()
    assert allowed is True
    assert reason == ALLOW


def test_a_raising_gate_check_fails_closed():
    """An exception inside the gate check must DENY, never propagate as a pass."""
    def boom(op_name: str):
        raise RuntimeError("gate store unreachable")

    policy = ExecutionPermissionPolicy(kill_switch=None, crypto_gate_check=boom)
    allowed, reason = policy.can_arm_crypto_signal()
    assert allowed is False
    assert "gate_error" in reason


def test_existing_forex_paths_are_unchanged_by_the_gate_seam():
    """Adding the GATE-10 seam must not alter any pre-existing order gate."""
    policy = ExecutionPermissionPolicy(kill_switch=None)
    for method in (
        policy.can_send_order,
        policy.can_cancel_order,
        policy.can_amend_order,
        policy.can_amend_sl_tp,
        policy.can_close_position,
    ):
        allowed, reason = method()
        assert allowed is False
        assert "not_initialized" in reason


def test_end_to_end_consume_then_arm_is_idempotent():
    """Full loop: consume the outbox once, then arm — replays change nothing."""
    consumer = OutboxConsumer()
    record = _record()

    def gate_check(op_name: str):
        results = consumer.consume([record], now=NOW)
        return (results[0].decision.allowed, results[0].decision.reason)

    policy = ExecutionPermissionPolicy(kill_switch=None, crypto_gate_check=gate_check)

    first_allowed, _ = policy.can_arm_crypto_signal()
    second_allowed, _ = policy.can_arm_crypto_signal()

    assert first_allowed is True
    assert second_allowed is True
    assert len(consumer) == 1


@pytest.mark.parametrize("bad_record", [None, "expired", "unratified", "wrong-kind"])
def test_every_invalid_record_shape_is_refused_at_the_boundary(bad_record, now=None):
    now = now or NOW
    if bad_record is None:
        record = None
    elif bad_record == "expired":
        record = _record(expires_at=now - timedelta(seconds=1))
    elif bad_record == "unratified":
        record = _record(ratified=False)
    else:
        record = _record(authorization=Authorization.DEMO_NOMINATION)

    def gate_check(op_name: str):
        decision = validate_gate_record(record, now=now, required=Authorization.ARMING_AUTHORIZATION)
        return (decision.allowed, decision.reason)

    policy = ExecutionPermissionPolicy(kill_switch=None, crypto_gate_check=gate_check)
    allowed, _ = policy.can_arm_crypto_signal()
    assert allowed is False
