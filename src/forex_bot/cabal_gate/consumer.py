"""consumer.py — GATE-10 consumer contract for the arming path.

GATE-10 is what makes the spec's S1 success condition checkable: *"a signal
reaches real money ONLY via … a valid gate record consumed by the arming path."*
Without it, "no unsigned path to money" is an assumption rather than a property.

Two obligations, both verified by integration test in
``tests/integration/cabal_gate/test_arming_contract.py``:

* **Refusal.** The arming path refuses to arm any live crypto signal that lacks
  a valid, unexpired gate record of the right authorization kind. Default is
  DENY, including when the consumer is handed nothing at all.
* **Idempotency.** Outbox consumption is idempotent: replaying the same record
  — in the same batch, or in a later batch, or after a restart — produces
  exactly one effect.

The module is deliberately side-effect-free in slice S1: it *decides* and
*records* what the execution modules would consume, but does not arm anything.
The demo-nomination/arming records themselves are GATE-7 outbox writes, owned by
slice S3/S4.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import datetime

from .types import Authorization, AuthorizationDecision, ConsumedRecord, GateRecord

#: Refusal reasons are stable strings so the audit trail can key on them.
DENY_NO_RECORD = "gate:no-record"
DENY_EXPIRED = "gate:record-expired"
DENY_NOT_RATIFIED = "gate:not-ratified"
DENY_WRONG_KIND = "gate:wrong-authorization-kind"
DENY_SIGNAL_MISMATCH = "gate:signal-mismatch"
ALLOW = "gate:valid"


def validate_gate_record(
    record: GateRecord | None,
    *,
    now: datetime,
    required: Authorization,
    signal: object = None,
) -> AuthorizationDecision:
    """Decide whether ``record`` authorizes the requested action.

    Every rejection path returns ``allowed=False`` with a reason; no exception
    escapes, so a caller cannot accidentally treat an error as a pass.
    """
    if record is None:
        return AuthorizationDecision(allowed=False, reason=DENY_NO_RECORD)

    if signal is not None and record.signal != signal:
        return AuthorizationDecision(
            allowed=False,
            reason=DENY_SIGNAL_MISMATCH,
            record_id=record.record_id,
        )

    if record.authorization is not required:
        return AuthorizationDecision(
            allowed=False,
            reason=DENY_WRONG_KIND,
            record_id=record.record_id,
        )

    if not record.ratified:
        return AuthorizationDecision(
            allowed=False,
            reason=DENY_NOT_RATIFIED,
            record_id=record.record_id,
        )

    if record.is_expired_at(now):
        return AuthorizationDecision(
            allowed=False,
            reason=DENY_EXPIRED,
            record_id=record.record_id,
        )

    return AuthorizationDecision(allowed=True, reason=ALLOW, record_id=record.record_id)


class OutboxConsumer:
    """Idempotent consumer of gate outbox records.

    Consumption is keyed by ``record_id``. A record already consumed in a prior
    call is reported with ``replayed=True`` and yields no new effect, so
    re-delivery of the outbox (at-least-once delivery is the normal case for an
    append-only JSONL store) cannot double-arm.
    """

    def __init__(self) -> None:
        self._consumed: dict[str, ConsumedRecord] = {}

    @property
    def consumed_ids(self) -> tuple[str, ...]:
        return tuple(self._consumed)

    def __len__(self) -> int:
        return len(self._consumed)

    def has_consumed(self, record_id: str) -> bool:
        return record_id in self._consumed

    def consume(
        self,
        records: Iterable[GateRecord],
        *,
        now: datetime,
        required: Authorization = Authorization.ARMING_AUTHORIZATION,
    ) -> list[ConsumedRecord]:
        """Consume a batch of records exactly once each.

        Returns one :class:`ConsumedRecord` per input record, in input order,
        with the decision that was taken. Replayed records carry the original
        decision so the caller sees a stable, replayable result.
        """
        results: list[ConsumedRecord] = []
        for record in records:
            prior = self._consumed.get(record.record_id)
            if prior is not None:
                results.append(replace(prior, replayed=True))
                continue

            decision = validate_gate_record(record, now=now, required=required, signal=None)
            result = ConsumedRecord(record=record, decision=decision, replayed=False)
            # Only a successful consumption marks the record as done. A refused
            # record may be re-presented later with corrected contents (for
            # example once Owner's sign-off exists), and must not be cached as a
            # terminal refusal forever.
            if decision.allowed:
                self._consumed[record.record_id] = result
            results.append(result)
        return results

    def arming_authorizations(
        self,
        records: Sequence[GateRecord],
        *,
        now: datetime,
    ) -> list[ConsumedRecord]:
        """Convenience wrapper: consume only arming-authorization records."""
        arming = [r for r in records if r.authorization is Authorization.ARMING_AUTHORIZATION]
        return self.consume(arming, now=now, required=Authorization.ARMING_AUTHORIZATION)


__all__ = [
    "ALLOW",
    "DENY_EXPIRED",
    "DENY_NOT_RATIFIED",
    "DENY_NO_RECORD",
    "DENY_SIGNAL_MISMATCH",
    "DENY_WRONG_KIND",
    "OutboxConsumer",
    "validate_gate_record",
]
