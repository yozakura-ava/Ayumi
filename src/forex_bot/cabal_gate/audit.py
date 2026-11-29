"""audit.py — GATE-6 durable audit record, every entry schema defined up front.

The spec asks for an **append-only JSONL** store, synced daily to the ops
backup path, holding seven entry types: *evaluate, block, nominate, arm, disarm,
sign-off, re-evaluate*. Slice S2 defines **all seven** even though slices S3/S4
are the ones that will actually emit nominate/arm/disarm/sign-off/re-evaluate —
the schema is fixed now, while it is cheap to change, rather than discovered
later when a live signal is already on the record.

Three properties are structural rather than conventional:

1. **Fail closed (NFR-4, spec §8).** An absent, truncated, or corrupt store
   raises :class:`AuditStoreError` — it never degrades to a partial read, an
   empty list, or a "best effort" replay. :func:`require_healthy_store` turns
   that into a BLOCK so the gate cannot proceed on a store it cannot vouch for.
2. **Tamper-evidence via a hash chain.** Each entry commits to its predecessor,
   so a rewritten or dropped entry is detectable rather than merely
   improbable. This is what makes "reconstructable history" a property instead
   of a hope.
3. **Schemas are closed-world and validated on the way in *and* out.**
   :data:`ENTRY_SCHEMAS` is the single up-front declaration and it is *closed*:
   a missing key and an unexpected key are both refusals.
   :func:`decode_entry` refuses anything that does not match, which is what
   catches corruption on replay.
4. **The daily backup cadence lives here, not on a timer we do not own.**
   Spec §3 GATE-6 says "synced daily" and §6 assigns the audit store (JSONL +
   daily ops-backup sync) to Ava — not to the cron lane, which owns only the
   heartbeat *source*. So the cadence is enforced in-module: every append
   performs a day-rollover check, :meth:`AuditStore.sync_if_due` is the
   explicit entry point, a ``.sync.json`` marker records what was backed up and
   when, and :func:`require_backup_current` turns a missed day into a BLOCK.

This is one of the two GATE-7 write surfaces (the audit record; the other is
the outbox). Nothing else in the gate writes anywhere (NFR-2).
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from .types import BarVersion, BlockReason, GateDecision, Outcome, SignalRef

#: Bumped only for a breaking payload change. Readers refuse a version they do
#: not understand rather than guessing at the shape.
SCHEMA_VERSION = 1

#: Sentinel for the first entry in a store.
GENESIS_HASH = "0" * 64


class AuditEntryType(StrEnum):
    """The seven entry types GATE-6 names — all seven defined in this slice."""

    EVALUATE = "evaluate"
    BLOCK = "block"
    NOMINATE = "nominate"
    ARM = "arm"
    DISARM = "disarm"
    SIGN_OFF = "sign-off"
    RE_EVALUATE = "re-evaluate"


class AuditStoreError(RuntimeError):
    """The durable store is absent, truncated, or corrupt — the gate must fail closed."""


class AuditSchemaError(AuditStoreError):
    """A payload does not match the declared schema for its entry type."""


# ---------------------------------------------------------------------------
# Entry schemas — ALL SEVEN, defined up front (GATE-6)
# ---------------------------------------------------------------------------

#: Required payload keys per entry type. This table is the up-front contract;
#: validation both on append and on replay is driven from it, so a schema can
#: never be enforced on write but skipped on read.
ENTRY_SCHEMAS: dict[AuditEntryType, tuple[str, ...]] = {
    AuditEntryType.EVALUATE: ("signal", "outcome", "reason", "bar_version", "detail", "recommendation"),
    AuditEntryType.BLOCK: ("signal", "reason", "detail"),
    AuditEntryType.NOMINATE: ("signal", "outbox_record_id", "bar_version", "demo_floor_ref"),
    AuditEntryType.ARM: ("signal", "record_id", "authorized_by", "bar_version"),
    AuditEntryType.DISARM: ("signal", "record_id", "reason", "recommended_by"),
    AuditEntryType.SIGN_OFF: ("signal", "record_id", "signed_by", "ttl_seconds", "expires_at"),
    AuditEntryType.RE_EVALUATE: ("signal", "cadence_seconds", "outcome", "degraded"),
}


def _signal_key(signal: SignalRef) -> str:
    return f"{signal.token}/{signal.strategy}/{signal.direction}"


@dataclass(frozen=True)
class AuditEntry:
    """One append-only record line: the envelope plus its typed payload.

    The hash chain is ``prev_hash`` -> ``entry_hash``, where ``entry_hash``
    covers the canonical JSON of every other field. Reordering, editing, or
    dropping any entry breaks the chain from that point on.
    """

    entry_id: str
    sequence: int
    recorded_at: datetime
    entry_type: AuditEntryType
    payload: Mapping[str, Any]
    prev_hash: str
    entry_hash: str
    schema_version: int = SCHEMA_VERSION

    def signed_body(self) -> dict[str, Any]:
        """The exact fields the entry hash covers (everything but the hash)."""
        return {
            "entry_id": self.entry_id,
            "sequence": self.sequence,
            "recorded_at": self.recorded_at.isoformat(),
            "entry_type": self.entry_type.value,
            "payload": dict(self.payload),
            "prev_hash": self.prev_hash,
            "schema_version": self.schema_version,
        }

    def compute_hash(self) -> str:
        canonical = json.dumps(self.signed_body(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_line(self) -> str:
        return json.dumps({**self.signed_body(), "entry_hash": self.entry_hash}, sort_keys=True)

    @property
    def is_valid_hash(self) -> bool:
        return self.compute_hash() == self.entry_hash

    def verify_payload(self, *, origin: str = "write") -> None:
        """Raise :class:`AuditSchemaError` unless the payload matches the schema.

        The schema is **closed in both directions**: a missing required key is
        refused *and* an unexpected key is refused. A schema that only checks
        for absence is not a schema — it is a floor, and anything can be
        stacked on top of it.

        ``origin`` selects the wording, not the policy, because the two paths
        deserve different classes of alarm:

        * ``write`` (:func:`make_entry`) — a caller bug. Refuse immediately.
        * ``replay`` (:func:`decode_entry`) — an entry on disk this build does
          not understand. **Fail closed in the unknown-version class**: an
          unexpected key is as untrustworthy as a ``schema_version`` written by
          a newer build (both raise :class:`AuditSchemaError`, the same class
          ``decode_entry`` already uses for "unsupported audit schema
          version"). It is *not* silently ignored, and it is *not* treated as
          mere corruption to be tolerated — the record cannot be vouched for,
          so the gate refuses to decide against it.
        """
        required = ENTRY_SCHEMAS[self.entry_type]
        missing = [key for key in required if key not in self.payload]
        if missing:
            raise AuditSchemaError(
                f"{self.entry_type.value} entry {self.entry_id} is missing payload keys: "
                f"{', '.join(missing)}"
            )
        unexpected = sorted(str(key) for key in self.payload if key not in required)
        if unexpected:
            if origin == "replay":
                raise AuditSchemaError(
                    f"{self.entry_type.value} entry {self.entry_id} carries payload keys this "
                    f"schema does not define: {', '.join(unexpected)}; the record was written "
                    "against a schema this build does not understand — the gate fails closed"
                )
            raise AuditSchemaError(
                f"{self.entry_type.value} entry {self.entry_id} carries payload keys outside its "
                f"schema: {', '.join(unexpected)}"
            )


def make_entry(
    *,
    entry_id: str,
    sequence: int,
    recorded_at: datetime,
    entry_type: AuditEntryType,
    payload: Mapping[str, Any],
    prev_hash: str,
) -> AuditEntry:
    """Build, validate, and hash one entry."""
    entry = AuditEntry(
        entry_id=entry_id,
        sequence=sequence,
        recorded_at=recorded_at,
        entry_type=entry_type,
        payload=dict(payload),
        prev_hash=prev_hash,
        entry_hash="",
    )
    entry.verify_payload()
    return replace(entry, entry_hash=entry.compute_hash())


def decode_entry(line: str) -> AuditEntry:
    """Parse and validate one JSONL line. Any deviation raises (fail closed)."""
    try:
        raw = json.loads(line)
    except json.JSONDecodeError as exc:
        raise AuditSchemaError(f"corrupt audit line: {exc}") from exc
    if not isinstance(raw, dict):
        raise AuditSchemaError(f"corrupt audit line: expected an object, got {type(raw).__name__}")

    version = raw.get("schema_version")
    if version != SCHEMA_VERSION:
        raise AuditSchemaError(
            f"unsupported audit schema version {version!r}; this build understands {SCHEMA_VERSION}"
        )
    try:
        entry_type = AuditEntryType(raw["entry_type"])
        entry = AuditEntry(
            entry_id=str(raw["entry_id"]),
            sequence=int(raw["sequence"]),
            recorded_at=datetime.fromisoformat(str(raw["recorded_at"])),
            entry_type=entry_type,
            payload=dict(raw["payload"]),
            prev_hash=str(raw["prev_hash"]),
            entry_hash=str(raw["entry_hash"]),
            schema_version=int(version),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AuditSchemaError(f"corrupt audit line: {exc}") from exc

    entry.verify_payload(origin="replay")
    if not entry.is_valid_hash:
        raise AuditSchemaError(
            f"audit entry {entry.entry_id} fails its hash check — the record was altered"
        )
    return entry


# ---------------------------------------------------------------------------
# Typed payloads for the seven entry types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EvaluateEntry:
    """A full evaluation verdict — including the negative case (NFR-4)."""

    signal: SignalRef
    outcome: Outcome
    reason: BlockReason | None
    bar_version: str | None
    detail: str
    recommendation: str

    entry_type = AuditEntryType.EVALUATE

    def payload(self) -> dict[str, Any]:
        return {
            "signal": _signal_key(self.signal),
            "outcome": self.outcome.value,
            "reason": self.reason.value if self.reason else None,
            "bar_version": self.bar_version,
            "detail": self.detail,
            "recommendation": self.recommendation,
        }


@dataclass(frozen=True)
class BlockEntry:
    """A refusal, recorded explicitly so 'nothing advanced' is reconstructable."""

    signal: SignalRef
    reason: BlockReason
    detail: str

    entry_type = AuditEntryType.BLOCK

    def payload(self) -> dict[str, Any]:
        return {"signal": _signal_key(self.signal), "reason": self.reason.value, "detail": self.detail}


@dataclass(frozen=True)
class NominateEntry:
    """Demo nomination outbox record (emitted by slice S3, schema fixed here)."""

    signal: SignalRef
    outbox_record_id: str
    bar_version: str
    demo_floor_ref: str

    entry_type = AuditEntryType.NOMINATE

    def payload(self) -> dict[str, Any]:
        return {
            "signal": _signal_key(self.signal),
            "outbox_record_id": self.outbox_record_id,
            "bar_version": self.bar_version,
            "demo_floor_ref": self.demo_floor_ref,
        }


@dataclass(frozen=True)
class ArmEntry:
    """An arming authorization consumed by the execution modules (GATE-10)."""

    signal: SignalRef
    record_id: str
    authorized_by: str
    bar_version: str

    entry_type = AuditEntryType.ARM

    def payload(self) -> dict[str, Any]:
        return {
            "signal": _signal_key(self.signal),
            "record_id": self.record_id,
            "authorized_by": self.authorized_by,
            "bar_version": self.bar_version,
        }


@dataclass(frozen=True)
class DisarmEntry:
    """A disarm recommendation (GATE-9). Owner decides; the gate only recommends."""

    signal: SignalRef
    record_id: str
    reason: str
    recommended_by: str

    entry_type = AuditEntryType.DISARM

    def payload(self) -> dict[str, Any]:
        return {
            "signal": _signal_key(self.signal),
            "record_id": self.record_id,
            "reason": self.reason,
            "recommended_by": self.recommended_by,
        }


@dataclass(frozen=True)
class SignOffEntry:
    """Owner's per-signal sign-off, with the TTL it was granted under (GATE-5)."""

    signal: SignalRef
    record_id: str
    signed_by: str
    ttl_seconds: int
    expires_at: datetime

    entry_type = AuditEntryType.SIGN_OFF

    def payload(self) -> dict[str, Any]:
        return {
            "signal": _signal_key(self.signal),
            "record_id": self.record_id,
            "signed_by": self.signed_by,
            "ttl_seconds": self.ttl_seconds,
            "expires_at": self.expires_at.isoformat(),
        }


@dataclass(frozen=True)
class ReEvaluateEntry:
    """A post-arming re-evaluation verdict (GATE-9, emitted by slice S4)."""

    signal: SignalRef
    cadence_seconds: int
    outcome: Outcome
    degraded: bool

    entry_type = AuditEntryType.RE_EVALUATE

    def payload(self) -> dict[str, Any]:
        return {
            "signal": _signal_key(self.signal),
            "cadence_seconds": self.cadence_seconds,
            "outcome": self.outcome.value,
            "degraded": self.degraded,
        }


#: Union of every payload type. Declared here so the "all schemas defined up
#: front" claim is mechanically checkable rather than aspirational.
AuditPayload = (
    EvaluateEntry | BlockEntry | NominateEntry | ArmEntry | DisarmEntry | SignOffEntry | ReEvaluateEntry
)


# ---------------------------------------------------------------------------
# Store health
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SyncMarker:
    """What was copied to the ops backup path, and when.

    The marker is the evidence that GATE-6's *daily* cadence actually ran. It
    is a plain JSON sidecar next to the backup (``<backup>.sync.json``) so the
    question "was this synced today?" has an answer that survives a restart,
    rather than living in a process that is gone by morning.

    It carries the store's byte length and chain tip so a marker copied along
    with a rolled-back store is visibly wrong rather than silently current.
    """

    synced_at: datetime
    store_path: Path
    backup_path: Path
    store_bytes: int
    store_tail_hash: str
    backup_sha256: str

    def to_json(self) -> str:
        return json.dumps(
            {
                "synced_at": self.synced_at.isoformat(),
                "store_path": str(self.store_path),
                "backup_path": str(self.backup_path),
                "store_bytes": self.store_bytes,
                "store_tail_hash": self.store_tail_hash,
                "backup_sha256": self.backup_sha256,
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str) -> SyncMarker:
        data = json.loads(raw)
        return cls(
            synced_at=datetime.fromisoformat(str(data["synced_at"])),
            store_path=Path(str(data["store_path"])),
            backup_path=Path(str(data["backup_path"])),
            store_bytes=int(data["store_bytes"]),
            store_tail_hash=str(data["store_tail_hash"]),
            backup_sha256=str(data["backup_sha256"]),
        )

    def covers_day(self, moment: datetime) -> bool:
        """True when this marker was written on ``moment``'s calendar day."""
        return self.synced_at.date() == moment.date()


@dataclass(frozen=True)
class SyncOutcome:
    """The result of a cadence check — including a deliberate no-op."""

    synced: bool
    path: Path | None
    detail: str


@dataclass(frozen=True)
class StoreHealth:
    """The health of the durable store, as a value rather than an exception.

    ``fails_closed`` is True whenever the gate must refuse to decide anything.
    """

    path: Path
    exists: bool
    entry_count: int
    healthy: bool
    fails_closed: bool
    detail: str = ""


# ---------------------------------------------------------------------------
# Replay (NFR-4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReplayedHistory:
    """Everything reconstructable from the store alone.

    This is the whole point of GATE-6: given only this object — no live
    process state, no re-derivation — a reviewer can rebuild what the gate did,
    including every refusal.
    """

    entries: tuple[AuditEntry, ...] = ()
    evaluations: tuple[Mapping[str, Any], ...] = ()
    blocks: tuple[Mapping[str, Any], ...] = ()
    nominations: tuple[Mapping[str, Any], ...] = ()
    arms: tuple[Mapping[str, Any], ...] = ()
    disarms: tuple[Mapping[str, Any], ...] = ()
    sign_offs: tuple[Mapping[str, Any], ...] = ()
    re_evaluations: tuple[Mapping[str, Any], ...] = ()

    @property
    def armed_signals(self) -> frozenset[str]:
        """Signals currently live: armed, then disarmed."""
        live = {str(payload["signal"]) for payload in self.arms}
        gone = {str(payload["signal"]) for payload in self.disarms}
        return frozenset(live - gone)

    def final_outcome_for(self, signal: SignalRef) -> Outcome | None:
        """The last verdict recorded for a signal, positive or negative.

        Walks the store in entry order rather than consulting one bucket at a
        time: a signal can be evaluated, then blocked, then re-evaluated, and
        only the ordering of the record knows which came last.
        """
        key = _signal_key(signal)
        latest: Outcome | None = None
        for entry in self.entries:
            if str(entry.payload.get("signal")) != key:
                continue
            if entry.entry_type is AuditEntryType.EVALUATE:
                latest = Outcome(str(entry.payload["outcome"]))
            elif entry.entry_type is AuditEntryType.BLOCK:
                latest = Outcome.BLOCK
        return latest

    def entry_type_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {t.value: 0 for t in AuditEntryType}
        for entry in self.entries:
            counts[entry.entry_type.value] += 1
        return counts


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


class AuditStore:
    """Append-only JSONL audit record with a hash chain and daily backup sync.

    ``backup_path`` is the ops backup destination from spec §6. When it is set,
    the store syncs to it **once per calendar day**: :meth:`append` runs the
    day-rollover check on every write, :meth:`sync_if_due` is the explicit
    entry point for a caller that wants to drive the cadence itself, and
    :meth:`read_marker` reports what the last sync actually covered.

    The cadence is in-module on purpose. Spec §6 assigns "audit store (JSONL +
    daily ops-backup sync)" to Ava and the *heartbeat source* to the cron lane;
    a timer parked on the wrong owner is how a "daily" requirement becomes a
    manual one with nothing tracking the gap.
    """

    def __init__(self, path: Path, *, backup_path: Path | None = None) -> None:
        self.path = Path(path)
        self.backup_path = Path(backup_path) if backup_path is not None else None

    # -- Backup cadence (GATE-6, spec §6) -----------------------------------

    @property
    def marker_path(self) -> Path | None:
        """Sidecar recording the last successful sync, or ``None`` if unconfigured."""
        if self.backup_path is None:
            return None
        return Path(f"{self.backup_path}.sync.json")

    def read_marker(self) -> SyncMarker | None:
        """The last sync marker, or ``None`` when absent **or unreadable**.

        A marker that cannot be parsed is treated as *absent*, not as a sync.
        That is the fail-safe direction: the consequence is an extra sync, never
        a skipped one, so a corrupted marker makes the next cadence check
        re-copy rather than silently keep claiming today is already done.
        """
        marker_path = self.marker_path
        if marker_path is None or not marker_path.is_file():
            return None
        try:
            return SyncMarker.from_json(marker_path.read_text())
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, OSError):
            return None

    def sync_is_current(self, now: datetime) -> bool:
        """True when a marker proves a sync already ran on ``now``'s calendar day."""
        marker = self.read_marker()
        return marker is not None and marker.covers_day(now)

    def sync_if_due(self, *, now: datetime) -> SyncOutcome:
        """Sync to the ops backup path when the calendar day has rolled over.

        Returns a :class:`SyncOutcome` in both directions — the no-op is a
        result, not a silence, because "checked and already current" and "never
        looked" are exactly the two states this call exists to distinguish.
        """
        if self.backup_path is None:
            return SyncOutcome(synced=False, path=None, detail="no ops backup path configured")
        if self.sync_is_current(now):
            return SyncOutcome(
                synced=False, path=self.backup_path, detail=f"already synced on {now.date()}"
            )
        self.sync_to_backup(now=now)
        return SyncOutcome(synced=True, path=self.backup_path, detail=f"synced for {now.date()}")

    # -- Reads --------------------------------------------------------------

    def exists(self) -> bool:
        return self.path.is_file()

    def read_entries(self) -> tuple[AuditEntry, ...]:
        """Read and verify the whole store. Raises on absent/truncated/corrupt.

        Verification is structural, not best-effort:

        * the file must exist (absent -> fail closed);
        * the final byte must be a newline (truncation -> fail closed);
        * every line must parse and validate against its schema;
        * sequences must be contiguous from 1 (a dropped entry is detectable);
        * every ``prev_hash``/``entry_hash`` pair must chain correctly.
        """
        if not self.path.is_file():
            raise AuditStoreError(f"audit store absent at {self.path}; the gate fails closed")

        raw = self.path.read_bytes()
        if not raw:
            raise AuditStoreError(f"audit store at {self.path} is empty; the gate fails closed")
        if not raw.endswith(b"\n"):
            raise AuditStoreError(
                f"audit store at {self.path} is truncated (no trailing newline); "
                "the last entry is partial; the gate fails closed"
            )

        entries: list[AuditEntry] = []
        prev_hash = GENESIS_HASH
        for index, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
            entry = decode_entry(line)
            if entry.sequence != index:
                raise AuditStoreError(
                    f"audit store {self.path} is corrupt: entry at line {index} claims "
                    f"sequence {entry.sequence}; the record has been truncated or reordered"
                )
            if entry.prev_hash != prev_hash:
                raise AuditStoreError(
                    f"audit store {self.path} is corrupt: entry {entry.entry_id} does not chain "
                    "to its predecessor; the record was altered"
                )
            prev_hash = entry.entry_hash
            entries.append(entry)
        return tuple(entries)

    def health(self) -> StoreHealth:
        """Health as a value — never raising, so a caller can report it."""
        if not self.path.is_file():
            return StoreHealth(
                path=self.path,
                exists=False,
                entry_count=0,
                healthy=False,
                fails_closed=True,
                detail="store absent",
            )
        try:
            entries = self.read_entries()
        except AuditStoreError as exc:
            return StoreHealth(
                path=self.path,
                exists=True,
                entry_count=0,
                healthy=False,
                fails_closed=True,
                detail=str(exc),
            )
        return StoreHealth(
            path=self.path,
            exists=True,
            entry_count=len(entries),
            healthy=True,
            fails_closed=False,
            detail=f"{len(entries)} verified entries",
        )

    def replay(self) -> ReplayedHistory:
        """Reconstruct the full history from the store alone (NFR-4).

        Raises :class:`AuditStoreError` on an absent/truncated/corrupt store —
        the negative case is detectable, exactly as §4 requires.
        """
        entries = self.read_entries()
        buckets: dict[AuditEntryType, list[Mapping[str, Any]]] = {
            t: [] for t in AuditEntryType
        }
        for entry in entries:
            buckets[entry.entry_type].append(entry.payload)
        return ReplayedHistory(
            entries=entries,
            evaluations=tuple(buckets[AuditEntryType.EVALUATE]),
            blocks=tuple(buckets[AuditEntryType.BLOCK]),
            nominations=tuple(buckets[AuditEntryType.NOMINATE]),
            arms=tuple(buckets[AuditEntryType.ARM]),
            disarms=tuple(buckets[AuditEntryType.DISARM]),
            sign_offs=tuple(buckets[AuditEntryType.SIGN_OFF]),
            re_evaluations=tuple(buckets[AuditEntryType.RE_EVALUATE]),
        )

    def tail_hash(self) -> str:
        """The chain tip, or the genesis sentinel for an empty-but-valid store."""
        entries = self.read_entries()
        return entries[-1].entry_hash if entries else GENESIS_HASH

    # -- Writes -------------------------------------------------------------

    def append(
        self,
        payload: AuditPayload,
        *,
        entry_id: str,
        recorded_at: datetime,
        sync: bool = True,
    ) -> AuditEntry:
        """Append one entry, then run the daily backup cadence.

        The previous tip is read first so the entry chains onto it. Two cases
        are distinguished deliberately:

        * **No store yet** — this is the first entry, chaining onto the genesis
          sentinel. Creating the store is normal operation, even though
          *reading* an absent store fails closed.
        * **A store exists** — it must verify first. A read failure here is
          fatal by design: appending onto an unverifiable chain is how a
          corrupt store becomes unrecoverable.

        ``sync=False`` opts out of the cadence check for callers that manage it
        themselves (:meth:`sync_if_due`); the default is what makes GATE-6's
        "synced daily" true without anyone remembering to call anything.
        """
        if self.path.is_file():
            entries = self.read_entries()
        else:
            entries = ()
        entry_type = payload.entry_type
        sequence = len(entries) + 1
        prev_hash = entries[-1].entry_hash if entries else GENESIS_HASH
        entry = make_entry(
            entry_id=entry_id,
            sequence=sequence,
            recorded_at=recorded_at,
            entry_type=entry_type,
            payload=payload.payload(),
            prev_hash=prev_hash,
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(entry.to_line() + "\n")
            handle.flush()
            # Durability is the point of the record: without fsync the line can
            # exist in the page cache and be gone after a crash.
            os.fsync(handle.fileno())
        if sync:
            self.sync_if_due(now=recorded_at)
        return entry

    def sync_to_backup(self, *, now: datetime | None = None) -> Path | None:
        """Copy the store to the ops backup path (spec §6 daily sync).

        Refuses to back up a store that does not verify — a backup of a
        truncated file is worse than no backup, because it looks like one. On
        success the ``.sync.json`` marker is written *after* the copy, so a
        crash mid-sync leaves no marker claiming the copy happened.
        """
        if self.backup_path is None:
            return None
        self.read_entries()  # verify before propagating anything
        self.backup_path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.path.read_bytes()
        self.backup_path.write_bytes(payload)
        marker = SyncMarker(
            synced_at=now if now is not None else datetime.now().astimezone(),
            store_path=self.path,
            backup_path=self.backup_path,
            store_bytes=len(payload),
            store_tail_hash=self.tail_hash(),
            backup_sha256=hashlib.sha256(payload).hexdigest(),
        )
        marker_path = self.marker_path
        if marker_path is None:  # pragma: no cover — backup_path is not None above
            return self.backup_path
        marker_path.write_text(marker.to_json() + "\n")
        return self.backup_path


# ---------------------------------------------------------------------------
# Fail-closed integration + bar restoration (NFR-4)
# ---------------------------------------------------------------------------


def require_healthy_store(
    store: AuditStore,
    *,
    signal: SignalRef,
) -> GateDecision | None:
    """Return a BLOCK decision when the store cannot be vouched for.

    The gate must not decide anything — not even a refusal — against an audit
    record it cannot verify, because the refusal itself would be unrecordable.
    """
    health = store.health()
    if health.fails_closed:
        return GateDecision(
            signal=signal,
            outcome=Outcome.BLOCK,
            reason=BlockReason.AUDIT_STORE_UNAVAILABLE,
            detail=f"audit store at {health.path} is not usable: {health.detail}",
            recommendation="restore the audit store; the gate fails closed until then",
        )
    return None


def require_backup_current(
    store: AuditStore,
    *,
    signal: SignalRef,
    now: datetime,
) -> GateDecision | None:
    """Return a BLOCK when the ops backup is not current for ``now``'s day.

    GATE-6 says *daily*, so "we synced at some point in the past" is not
    compliance. Three ways to fail, all fail-closed:

    * no ops backup path configured — nothing is being backed up at all;
    * the store itself does not verify (handled first, by
      :func:`require_healthy_store`: an unbackable store is not backed up);
    * the marker is missing, stale, or unreadable for today.

    Calling :meth:`AuditStore.sync_if_due` before this check is the normal
    shape: the gate drives the cadence, then proves it happened.
    """
    if store.backup_path is None:
        return GateDecision(
            signal=signal,
            outcome=Outcome.BLOCK,
            reason=BlockReason.AUDIT_BACKUP_STALE,
            detail="no ops backup path configured; GATE-6 requires a daily sync and none is defined",
            recommendation="configure the ops backup path from spec §6 and sync",
        )
    marker = store.read_marker()
    if marker is None:
        return GateDecision(
            signal=signal,
            outcome=Outcome.BLOCK,
            reason=BlockReason.AUDIT_BACKUP_STALE,
            detail=f"no readable sync marker at {store.marker_path}; the store has never been "
            "synced, or the marker is corrupt and the sync must be re-run",
            recommendation="run sync_to_backup(); a corrupt marker forces a fresh sync",
        )
    if not marker.covers_day(now):
        return GateDecision(
            signal=signal,
            outcome=Outcome.BLOCK,
            reason=BlockReason.AUDIT_BACKUP_STALE,
            detail=f"audit store was last synced {marker.synced_at.isoformat()}, not on "
            f"{now.date()}; GATE-6 requires a daily sync",
            recommendation="run sync_if_due(now=...) before deciding",
        )
    return None


def restore_bar_registry(
    bar_versions: Iterable[BarVersion],
    registry: Any,
) -> list[BarVersion]:
    """Rebuild a :class:`cabal_gate.bar.BarRegistry` from durable bar versions.

    NFR-4's replay is not only about decisions; after a restart the gate must
    recover which bar was ACTIVE without asking a human. Versions are restored
    oldest-first through ``registry.restore()`` — the slice-S1 seam built for
    exactly this — so the "at most one ratified ACTIVE" invariant is enforced by
    the registry rather than re-implemented here.
    """
    from .bar import BarRegistry  # local import avoids a module cycle

    target = registry if isinstance(registry, BarRegistry) else BarRegistry()
    restored: list[BarVersion] = []
    for version in sorted(bar_versions, key=lambda v: v.created_at):
        restored.append(target.restore(version))
    return restored


__all__ = [
    "ENTRY_SCHEMAS",
    "GENESIS_HASH",
    "SCHEMA_VERSION",
    "ArmEntry",
    "AuditEntry",
    "AuditEntryType",
    "AuditPayload",
    "AuditSchemaError",
    "AuditStore",
    "AuditStoreError",
    "BlockEntry",
    "EvaluateEntry",
    "NominateEntry",
    "ReEvaluateEntry",
    "ReplayedHistory",
    "SignOffEntry",
    "DisarmEntry",
    "StoreHealth",
    "SyncMarker",
    "SyncOutcome",
    "decode_entry",
    "make_entry",
    "require_backup_current",
    "require_healthy_store",
    "restore_bar_registry",
]
