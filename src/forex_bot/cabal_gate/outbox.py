"""outbox.py — GATE-7's second write surface: the demo-nomination outbox.

Spec §7 S3: *"nomination record, demo metrics join, floor check."* The
specification is careful about what a nomination **is**, and this module exists
because of that care: nomination is an **outbox record, not an order**. The
gate's whole demonstrated competence so far has been refusing to act; this is
the first place it writes something the execution side will read, and the
distinction has to survive in the type. A :class:`GateRecord` here is a signed
*proposal to evaluate* — nothing in this module places, sizes, prices, or
routes an order, and there is no import of the execution modules to make it
possible to do so by accident.

**This is one of exactly two places the gate writes** (GATE-7). The other is
the audit record in :mod:`cabal_gate.audit`. Every filesystem mutator in this
module is called on ``self.path``, and nothing else — the fence is asserted
statically over the whole package by
``tests/unit/cabal_gate/test_evidence.py::scan_write_violations``, with this
module named in ``ALLOWED_WRITE_MODULES``. Adding a third writing module breaks
that test until someone names it as a GATE-7 surface.

Three properties are load-bearing and encoded structurally:

1. **Exactly one record per nomination.** :meth:`OutboxStore.emit` is keyed by
   ``record_id``: re-emitting a record that is already on disk appends nothing
   and reports ``emitted=False``. A gate that re-evaluated its own active bar
   twice would otherwise leave two nomination lines, and a consumer that
   replays at-least-once would act on the duplicate.
2. **A reused ``record_id`` with different contents is refused**, not
   overwritten and not tolerated. Two different payloads under one id is
   either a bug or tampering, and both deserve a loud failure.
3. **Closed-world decoding.** :func:`decode_record` refuses an unknown key,
   a missing key, or an unknown ``schema_version`` — the same discipline slice
   S2 brought to the audit store's entry schemas. A record this build cannot
   vouch for is not consumed.

The arming-authorization **shape** is defined here (it is the same
:class:`GateRecord` with a different ``authorization`` kind, so the outbox line
format does not have to change in S4), but the arming **flow** is not built:
:meth:`build_arming_authorization` is a record factory that S4 drives from
Owner's sign-off, and nothing in this slice emits one.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .types import Authorization, GateRecord, SignalRef

#: Bumped only for a breaking line-format change. A reader refuses a version it
#: does not understand rather than guessing at the shape.
OUTBOX_SCHEMA_VERSION = 1

#: Every key a stored outbox line may carry. Closed in both directions.
OUTBOX_RECORD_KEYS: tuple[str, ...] = (
    "schema_version",
    "record_id",
    "signal",
    "authorization",
    "bar_version",
    "issued_at",
    "expires_at",
    "ratified",
    "consumed",
)


class OutboxError(RuntimeError):
    """The outbox is absent, truncated, or corrupt — the gate must fail closed."""


class OutboxRecordError(OutboxError):
    """A record does not match the declared outbox schema."""


# ---------------------------------------------------------------------------
# Record construction
# ---------------------------------------------------------------------------


def build_demo_nomination(
    *,
    signal: SignalRef,
    bar_version: str,
    issued_at: datetime,
    ttl_seconds: int,
    record_id: str,
) -> GateRecord:
    """Build the demo-nomination record for a paper-bar passer.

    ``ttl_seconds`` is the bar's ``demo_evidence_max_age_seconds``: a
    nomination is an offer to measure, and it stops being a live offer once the
    measurement it authorizes would be too old to judge. The caller is
    responsible for refusing an unbound ``ttl_seconds`` before getting here —
    see :mod:`cabal_gate.demo`, which is where that check lives, because the
    demo floor and the record's expiry are two readings of the same number.

    ``ratified`` is True: the bar itself is the ratification for a *demo*
    nomination. That is not a licence to touch money — an arming authorization
    carries Owner's own sign-off (S4) and is a different record kind, refused by
    :mod:`cabal_gate.consumer` when the kind does not match.
    """
    if ttl_seconds <= 0:
        raise OutboxRecordError(
            f"demo nomination {record_id} needs a positive ttl_seconds, got {ttl_seconds}"
        )
    return GateRecord(
        record_id=record_id,
        signal=signal,
        bar_version=bar_version,
        authorization=Authorization.DEMO_NOMINATION,
        issued_at=issued_at,
        expires_at=issued_at + timedelta(seconds=ttl_seconds),
        ratified=True,
        consumed=False,
    )


def build_arming_authorization(
    *,
    signal: SignalRef,
    bar_version: str,
    issued_at: datetime,
    ttl_seconds: int,
    record_id: str,
    ratified: bool,
) -> GateRecord:
    """The arming-authorization **shape**, reserved for S4.

    Defined in S3 so the outbox line format and
    :class:`~cabal_gate.types.Authorization` are settled before any consumer
    depends on them, and so S4 does not have to come back and change this
    module's on-disk format. No caller in S3 emits one: the arming flow,
    Owner's sign-off record, and the TTL enforcement are S4's, and a record
    built here with ``ratified=False`` is refused by the GATE-10 consumer
    regardless of anything else it says about itself.
    """
    if ttl_seconds <= 0:
        raise OutboxRecordError(
            f"arming authorization {record_id} needs a positive ttl_seconds, got {ttl_seconds}"
        )
    return GateRecord(
        record_id=record_id,
        signal=signal,
        bar_version=bar_version,
        authorization=Authorization.ARMING_AUTHORIZATION,
        issued_at=issued_at,
        expires_at=issued_at + timedelta(seconds=ttl_seconds),
        ratified=ratified,
        consumed=False,
    )


# ---------------------------------------------------------------------------
# Line format
# ---------------------------------------------------------------------------


def encode_record(record: GateRecord) -> str:
    """Canonical JSON for one record. Sort keys so a re-encode is byte-stable."""
    return json.dumps(
        {
            "schema_version": OUTBOX_SCHEMA_VERSION,
            "record_id": record.record_id,
            "signal": {
                "token": record.signal.token,
                "strategy": record.signal.strategy,
                "direction": record.signal.direction,
            },
            "authorization": record.authorization.value,
            "bar_version": record.bar_version,
            "issued_at": record.issued_at.isoformat(),
            "expires_at": record.expires_at.isoformat(),
            "ratified": record.ratified,
            "consumed": record.consumed,
        },
        sort_keys=True,
    )


def decode_record(line: str) -> GateRecord:
    """Parse and validate one JSONL line. Any deviation raises (fail closed)."""
    try:
        payload = json.loads(line)
    except json.JSONDecodeError as exc:
        raise OutboxRecordError(f"outbox line is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise OutboxRecordError("outbox line is not a JSON object")

    version = payload.get("schema_version")
    if version != OUTBOX_SCHEMA_VERSION:
        raise OutboxRecordError(
            f"unsupported outbox schema version {version!r}; this build understands "
            f"{OUTBOX_SCHEMA_VERSION} and refuses to guess"
        )

    missing = [key for key in OUTBOX_RECORD_KEYS if key not in payload]
    if missing:
        raise OutboxRecordError(f"outbox record is missing keys: {', '.join(missing)}")
    unexpected = sorted(set(payload) - set(OUTBOX_RECORD_KEYS))
    if unexpected:
        raise OutboxRecordError(
            f"outbox record carries keys this build does not understand: {', '.join(unexpected)}"
        )

    signal = payload["signal"]
    if not isinstance(signal, dict) or set(signal) != {"token", "strategy", "direction"}:
        raise OutboxRecordError("outbox record has a malformed signal block")

    try:
        authorization = Authorization(payload["authorization"])
        issued_at = datetime.fromisoformat(payload["issued_at"])
        expires_at = datetime.fromisoformat(payload["expires_at"])
    except ValueError as exc:
        raise OutboxRecordError(f"outbox record has an uninterpretable field: {exc}") from exc

    return GateRecord(
        record_id=payload["record_id"],
        signal=SignalRef(
            token=signal["token"], strategy=signal["strategy"], direction=signal["direction"]
        ),
        bar_version=payload["bar_version"],
        authorization=authorization,
        issued_at=issued_at,
        expires_at=expires_at,
        ratified=bool(payload["ratified"]),
        consumed=bool(payload["consumed"]),
    )


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OutboxEmission:
    """The result of offering a record to the store.

    ``emitted=False`` means the record was already there: the store was not
    touched. ``record`` is always the canonical stored record, so a caller that
    re-emits learns what is actually on disk rather than what it hoped to put
    there.
    """

    record: GateRecord
    emitted: bool

    @property
    def record_id(self) -> str:
        return self.record.record_id


class OutboxStore:
    """Append-only JSONL outbox — GATE-7's second write surface.

    Constructed from a path and writes to that path and nowhere else. There is
    no backup destination, no marker, no secondary file: the audit store has
    three write destinations because GATE-6 asks for a daily ops backup, and
    GATE-7 asks for exactly one outbox record. Adding a third destination here
    would be a third write surface, not a robustness feature.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    # -- Reads --------------------------------------------------------------

    def exists(self) -> bool:
        return self.path.is_file()

    def read_records(self) -> tuple[GateRecord, ...]:
        """Read and validate the whole outbox. Raises on absent/truncated/corrupt.

        An absent outbox is **not** an error here (the gate may never have
        nominated anything); an empty-but-present file is, because it means the
        store was created and then lost. Truncation is detected the same way the
        audit store detects it: the final byte must be a newline.
        """
        if not self.path.is_file():
            return ()
        raw = self.path.read_bytes()
        if not raw:
            raise OutboxError(f"outbox at {self.path} exists but is empty; the gate fails closed")
        if not raw.endswith(b"\n"):
            raise OutboxError(
                f"outbox at {self.path} is truncated (no trailing newline); "
                "the last record is partial; the gate fails closed"
            )
        return tuple(decode_record(line) for line in raw.decode("utf-8").splitlines())

    def record_ids(self) -> tuple[str, ...]:
        return tuple(record.record_id for record in self.read_records())

    def has_record(self, record_id: str) -> bool:
        return any(record.record_id == record_id for record in self.read_records())

    def get(self, record_id: str) -> GateRecord | None:
        for record in self.read_records():
            if record.record_id == record_id:
                return record
        return None

    def records_of_kind(self, kind: Authorization) -> tuple[GateRecord, ...]:
        return tuple(r for r in self.read_records() if r.authorization is kind)

    def demo_nominations(self) -> tuple[GateRecord, ...]:
        """Every nomination on record, in emission order."""
        return self.records_of_kind(Authorization.DEMO_NOMINATION)

    # -- Writes -------------------------------------------------------------

    def emit(self, record: GateRecord) -> OutboxEmission:
        """Append ``record`` unless its ``record_id`` is already stored.

        Idempotent by ``record_id``. Re-emitting is how an at-least-once
        producer and an append-only store agree on exactly-once *effect*, and it
        is why the gate can re-run its own evaluation without leaving a second
        nomination line behind.

        A record id already present with **different** contents is refused
        (:class:`OutboxRecordError`) rather than appended: two payloads under
        one id is either a caller bug or an attempt to make the second one look
        like the first, and neither should resolve to a silent overwrite.
        """
        existing = self.get(record.record_id)
        if existing is not None:
            if encode_record(existing) != encode_record(record):
                raise OutboxRecordError(
                    f"outbox record_id {record.record_id!r} already exists with different "
                    "contents; refusing to overwrite or duplicate it"
                )
            return OutboxEmission(record=existing, emitted=False)

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(encode_record(record) + "\n")
            handle.flush()
            # Same durability argument as the audit store: without fsync the line
            # can live in the page cache and be gone after a crash, and a lost
            # nomination is a lost measurement request.
            os.fsync(handle.fileno())
        return OutboxEmission(record=record, emitted=True)


__all__ = [
    "OUTBOX_RECORD_KEYS",
    "OUTBOX_SCHEMA_VERSION",
    "OutboxEmission",
    "OutboxError",
    "OutboxRecordError",
    "OutboxStore",
    "build_arming_authorization",
    "build_demo_nomination",
    "decode_record",
    "encode_record",
]
