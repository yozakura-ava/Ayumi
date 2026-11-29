"""GATE-6 + NFR-4 acceptance checks (spec §9).

Covers: replay from the store alone (including the negative case), and the
truncation/corruption fixtures that must fail closed.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

import pytest
from cabal_gate.audit import (
    ENTRY_SCHEMAS,
    SCHEMA_VERSION,
    ArmEntry,
    AuditEntryType,
    AuditSchemaError,
    AuditStore,
    AuditStoreError,
    BlockEntry,
    EvaluateEntry,
    NominateEntry,
    ReEvaluateEntry,
    SignOffEntry,
    decode_entry,
    make_entry,
    require_backup_current,
    require_healthy_store,
    restore_bar_registry,
)
from cabal_gate.types import BarStatus, BlockReason, Outcome

from tests.unit.cabal_gate.conftest import NOW, make_bar

# ---------------------------------------------------------------------------
# All seven schemas defined UP FRONT (spec §3 GATE-6)
# ---------------------------------------------------------------------------


def test_every_named_entry_type_has_a_schema_in_this_slice():
    """evaluate/block/nominate/arm/disarm/sign-off/re-evaluate — all seven.

    S3/S4 emit nominate/arm/disarm/sign-off/re-evaluate, but the schemas are
    fixed here, while changing them is still cheap.
    """
    assert set(ENTRY_SCHEMAS) == set(AuditEntryType)
    assert len(ENTRY_SCHEMAS) == 7
    assert "sign-off" in {t.value for t in AuditEntryType}
    assert "re-evaluate" in {t.value for t in AuditEntryType}


def test_all_seven_payload_types_round_trip_through_the_schema(signal):
    """Every payload type produces a payload its own schema accepts."""
    from cabal_gate.audit import DisarmEntry

    expires = NOW + timedelta(days=7)
    payloads = [
        EvaluateEntry(signal, Outcome.PASS, None, "bar-1.0.0", "clears bar", "next: demo"),
        BlockEntry(signal, BlockReason.EVIDENCE_STALE, "heartbeat 99k > 300"),
        NominateEntry(signal, "rec-1", "bar-1.0.0", "floor@bar-1.0.0"),
        ArmEntry(signal, "rec-2", "ava", "bar-1.0.0"),
        DisarmEntry(signal, "rec-2", "degraded-live-signal", "gate"),
        SignOffEntry(signal, "rec-3", "owner", 604800, expires),
        ReEvaluateEntry(signal, 86_400, Outcome.BLOCK, True),
    ]
    assert len(payloads) == 7
    for payload in payloads:
        body = payload.payload()
        required = ENTRY_SCHEMAS[payload.entry_type]
        assert all(key in body for key in required), payload.entry_type


# ---------------------------------------------------------------------------
# NFR-4: replay from the store alone, INCLUDING the negative case
# ---------------------------------------------------------------------------


def _store(tmp_path) -> AuditStore:
    return AuditStore(tmp_path / "gate-audit.jsonl", backup_path=tmp_path / "backup" / "audit.jsonl")


def _seed_positive_and_negative(store: AuditStore, signal) -> None:
    store.append(
        EvaluateEntry(signal, Outcome.PASS, None, "bar-1.0.0", "clears bar", "demo"),
        entry_id="e1",
        recorded_at=NOW,
    )
    store.append(
        BlockEntry(signal, BlockReason.HEARTBEAT_ABSENT, "no heartbeat file"),
        entry_id="e2",
        recorded_at=NOW + timedelta(minutes=5),
    )
    store.append(
        ArmEntry(signal, "rec-9", "ava", "bar-1.0.0"),
        entry_id="e3",
        recorded_at=NOW + timedelta(minutes=10),
    )


def test_replay_reconstructs_the_decision_history_from_the_store_alone(tmp_path, signal):
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)

    # A brand-new store handle with no in-process state at all.
    history = AuditStore(store.path).replay()

    assert [e.entry_type for e in history.entries] == [
        AuditEntryType.EVALUATE,
        AuditEntryType.BLOCK,
        AuditEntryType.ARM,
    ]
    assert history.evaluations[0]["outcome"] == Outcome.PASS.value
    assert history.blocks[0]["reason"] == BlockReason.HEARTBEAT_ABSENT.value


def test_replay_includes_the_negative_case(tmp_path, signal):
    """The refusals are as reconstructable as the passes (NFR-4)."""
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)

    history = AuditStore(store.path).replay()
    assert len(history.blocks) == 1
    # The LAST verdict for this signal is a block, and replay says so.
    assert history.final_outcome_for(signal) is Outcome.BLOCK


def test_replay_reconstructs_the_live_signal_set(tmp_path, signal):
    from cabal_gate.audit import DisarmEntry

    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)
    store.append(
        DisarmEntry(signal, "rec-9", "degraded-live-signal", "gate"),
        entry_id="e4",
        recorded_at=NOW + timedelta(days=1),
    )

    history = AuditStore(store.path).replay()
    assert history.armed_signals == frozenset()
    assert history.entry_type_counts()[AuditEntryType.ARM.value] == 1


def test_entries_are_hash_chained(tmp_path, signal):
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)

    entries = store.read_entries()
    assert entries[0].prev_hash == "0" * 64
    for earlier, later in zip(entries, entries[1:], strict=False):
        assert later.prev_hash == earlier.entry_hash
    assert all(entry.is_valid_hash for entry in entries)


def test_sequences_are_contiguous_from_one(tmp_path, signal):
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)
    assert [e.sequence for e in store.read_entries()] == [1, 2, 3]


# ---------------------------------------------------------------------------
# Fail-closed: absent, empty, truncated, corrupt
# ---------------------------------------------------------------------------


def test_an_absent_store_fails_closed(tmp_path, signal):
    store = _store(tmp_path)
    assert not store.exists()

    with pytest.raises(AuditStoreError, match="absent"):
        store.replay()

    health = store.health()
    assert health.fails_closed
    decision = require_healthy_store(store, signal=signal)
    assert decision is not None
    assert decision.reason is BlockReason.AUDIT_STORE_UNAVAILABLE


def test_an_empty_store_fails_closed(tmp_path):
    """Zero entries is not a clean slate — it is no evidence of anything."""
    store = _store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("")

    with pytest.raises(AuditStoreError, match="empty"):
        store.replay()
    assert store.health().fails_closed


def test_a_truncated_store_fails_closed(tmp_path, signal):
    """The hostile fixture: a partially-written final line."""
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)

    raw = store.path.read_bytes()
    store.path.write_bytes(raw[:-20])  # chop the tail mid-line, no trailing newline

    with pytest.raises(AuditStoreError, match="truncated"):
        store.replay()
    assert store.health().fails_closed
    assert require_healthy_store(store, signal=signal) is not None


def test_a_corrupted_payload_fails_closed(tmp_path, signal):
    """A tampered value is detected by the hash chain, not by optimism."""
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)

    lines = store.path.read_text().splitlines()
    payload = json.loads(lines[0])
    payload["payload"]["detail"] = "clears bar (edited to say something nicer)"
    lines[0] = json.dumps(payload, sort_keys=True)
    store.path.write_text("\n".join(lines) + "\n")

    with pytest.raises(AuditStoreError, match="hash check"):
        store.replay()
    assert store.health().fails_closed


def test_a_dropped_middle_entry_is_detected(tmp_path, signal):
    """Deleting a line cannot pass as a shorter history."""
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)

    lines = store.path.read_text().splitlines()
    del lines[1]
    store.path.write_text("\n".join(lines) + "\n")

    with pytest.raises(AuditStoreError, match="truncated or reordered"):
        store.replay()


def test_an_unknown_schema_version_is_refused(tmp_path):
    """A reader must not guess at a payload shape it does not understand."""
    store = _store(tmp_path)
    store.append(_a_block(), entry_id="e1", recorded_at=NOW)
    lines = store.path.read_text().splitlines()
    raw = json.loads(lines[0])
    raw["schema_version"] = SCHEMA_VERSION + 99
    lines[0] = json.dumps(raw, sort_keys=True)
    store.path.write_text("\n".join(lines) + "\n")

    with pytest.raises(AuditStoreError, match="schema version"):
        store.replay()


def _a_block():
    from tests.unit.cabal_gate.conftest import SIGNAL

    return BlockEntry(SIGNAL, BlockReason.EVIDENCE_STALE, "stale")


def test_a_schema_violating_payload_cannot_be_appended(tmp_path, signal):
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class BadBlock:
        signal: object
        reason: object
        detail: str
        entry_type = AuditEntryType.BLOCK

        def payload(self):
            return {"signal": "x", "reason": "y"}  # no 'detail'

    store = _store(tmp_path)
    with pytest.raises(AuditStoreError, match="missing payload keys"):
        store.append(BadBlock(signal, BlockReason.BELOW_BAR, "x"), entry_id="bad", recorded_at=NOW)
    assert not store.path.exists()


def test_decode_entry_rejects_a_non_object_line():
    with pytest.raises(AuditStoreError):
        decode_entry("[1, 2, 3]\n")


# ---------------------------------------------------------------------------
# Daily sync to the ops backup path (spec §6)
# ---------------------------------------------------------------------------


def test_sync_to_backup_copies_the_verified_store(tmp_path, signal):
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)

    destination = store.sync_to_backup()
    assert destination is not None
    assert destination.exists()
    assert destination.read_bytes() == store.path.read_bytes()
    assert AuditStore(destination).health().healthy


def test_sync_refuses_to_back_up_a_corrupt_store(tmp_path, signal):
    """A backup of a truncated file is worse than none — it looks legitimate.

    The last good snapshot stays exactly as it was: the refusal is a refusal to
    *propagate*, not a replacement of what is already safely backed up.
    """
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)
    assert store.backup_path is not None
    good_backup = store.backup_path.read_bytes()
    good_marker = store.marker_path.read_bytes()  # type: ignore[union-attr]

    store.path.write_bytes(store.path.read_bytes()[:-10])

    with pytest.raises(AuditStoreError):
        store.sync_to_backup()
    assert store.backup_path.read_bytes() == good_backup
    assert store.marker_path.read_bytes() == good_marker  # type: ignore[union-attr]
    assert AuditStore(store.backup_path).health().healthy


def test_append_refuses_to_extend_an_unverifiable_chain(tmp_path, signal):
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)
    store.path.write_bytes(store.path.read_bytes()[:-20])

    with pytest.raises(AuditStoreError):
        store.append(_a_block(), entry_id="e9", recorded_at=NOW)


def test_a_healthy_store_does_not_block(signal, tmp_path):
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)
    assert require_healthy_store(store, signal=signal) is None


# ---------------------------------------------------------------------------
# GATE-6 cadence: "synced DAILY" is a property of the module, not a wish
# (spec §3 GATE-6 + §6, where the audit store and its daily sync are Ava's —
# the cron lane owns only the heartbeat *source*)
# ---------------------------------------------------------------------------


def test_an_append_on_a_new_day_fires_the_daily_sync(tmp_path, signal):
    store = _store(tmp_path)
    store.append(_a_block(), entry_id="e1", recorded_at=NOW)
    day_one = store.backup_path.read_bytes()

    store.append(_a_block(), entry_id="e2", recorded_at=NOW + timedelta(days=1))

    assert store.backup_path.read_bytes() != day_one
    assert store.read_marker().synced_at.date() == (NOW + timedelta(days=1)).date()


def test_a_second_append_on_the_same_day_does_not_resync(tmp_path, signal):
    """The no-op is the half that matters: daily means once a day, not once a write."""
    store = _store(tmp_path)
    store.append(_a_block(), entry_id="e1", recorded_at=NOW)
    marker_after_first = store.marker_path.read_bytes()

    store.append(_a_block(), entry_id="e2", recorded_at=NOW + timedelta(hours=3))

    assert store.marker_path.read_bytes() == marker_after_first
    assert store.sync_is_current(NOW + timedelta(hours=3))
    assert len(store.path.read_text().splitlines()) == 2


def test_sync_if_due_reports_a_same_day_no_op_rather_than_silence(tmp_path, signal):
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)

    outcome = store.sync_if_due(now=NOW)
    assert outcome.synced is False
    assert outcome.detail == f"already synced on {NOW.date()}"


def test_sync_if_due_refuses_an_unverified_store(tmp_path, signal):
    """The daily cadence cannot become a daily corruption pump."""
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)
    store.path.write_bytes(store.path.read_bytes()[:-10])

    with pytest.raises(AuditStoreError):
        store.sync_if_due(now=NOW + timedelta(days=1))


def test_a_corrupted_sync_marker_forces_the_next_sync_to_rerun(tmp_path, signal):
    """An unreadable marker is treated as absent — extra sync, never a skipped one."""
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)
    store.marker_path.write_text("{not json at all")

    assert store.read_marker() is None
    assert store.sync_is_current(NOW) is False

    outcome = store.sync_if_due(now=NOW)
    assert outcome.synced is True
    assert store.read_marker() is not None
    assert require_backup_current(store, signal=signal, now=NOW) is None


def test_the_marker_records_what_was_actually_backed_up(tmp_path, signal):
    """The marker describes the *snapshot*, which may trail the live store.

    Three appends on one day produce one sync, so the store legitimately grows
    past what was copied. What must hold is that the marker matches the backup
    file byte for byte — otherwise it would be claiming a sync it did not do.
    """
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)

    marker = store.read_marker()
    assert marker.store_bytes == store.backup_path.stat().st_size
    assert marker.store_tail_hash == AuditStore(store.backup_path).tail_hash()
    assert marker.backup_sha256 == hashlib.sha256(store.backup_path.read_bytes()).hexdigest()
    assert marker.store_bytes < store.path.stat().st_size  # one sync, three appends


def test_a_rolled_over_day_blocks_the_gate_until_the_sync_runs(tmp_path, signal):
    store = _store(tmp_path)
    _seed_positive_and_negative(store, signal)

    tomorrow = NOW + timedelta(days=1)
    decision = require_backup_current(store, signal=signal, now=tomorrow)
    assert decision is not None
    assert decision.reason is BlockReason.AUDIT_BACKUP_STALE

    store.sync_if_due(now=tomorrow)
    assert require_backup_current(store, signal=signal, now=tomorrow) is None


def test_a_store_with_no_backup_path_blocks_the_gate(tmp_path, signal):
    """GATE-6 says daily; a store that backs up nowhere is not compliant."""
    store = AuditStore(tmp_path / "gate-audit.jsonl")
    _seed_positive_and_negative(store, signal)

    decision = require_backup_current(store, signal=signal, now=NOW)
    assert decision is not None
    assert decision.reason is BlockReason.AUDIT_BACKUP_STALE
    assert store.sync_if_due(now=NOW).synced is False


# ---------------------------------------------------------------------------
# Closed-world schemas: unknown payload keys are refused on write AND replay
# ---------------------------------------------------------------------------


def test_a_payload_with_an_extra_key_is_refused_on_write(tmp_path, signal):
    """A schema that only checks for missing keys is a floor, not a schema."""

    @dataclass(frozen=True)
    class ChattyBlock:
        signal: object
        reason: object
        detail: str
        entry_type = AuditEntryType.BLOCK

        def payload(self):
            return {"signal": "x", "reason": "y", "detail": "z", "surprise": "extra"}

    store = _store(tmp_path)
    with pytest.raises(AuditSchemaError, match="outside its schema"):
        store.append(ChattyBlock(signal, BlockReason.BELOW_BAR, "z"), entry_id="bad", recorded_at=NOW)
    assert not store.path.exists()


def test_a_rehashed_entry_carrying_an_unknown_key_fails_closed_on_replay(tmp_path, signal):
    """Rin's round-1 probe: extra key + a recomputed hash, so the chain still verifies.

    The hash chain protects the record from alteration, not from being written
    by a build with a different schema. An unexpected key on replay is refused
    in the unknown-version class — the same refusal as a ``schema_version``
    this build does not understand — rather than ignored.
    """
    store = _store(tmp_path)
    store.append(_a_block(), entry_id="e1", recorded_at=NOW)

    raw = json.loads(store.path.read_text().splitlines()[0])
    raw["payload"]["unexpected_extra_key"] = "injected"
    signed = {k: v for k, v in raw.items() if k != "entry_hash"}
    raw["entry_hash"] = hashlib.sha256(
        json.dumps(signed, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    store.path.write_text(json.dumps(raw, sort_keys=True) + "\n")

    with pytest.raises(AuditSchemaError, match="does not define"):
        store.replay()
    assert store.health().fails_closed
    assert require_healthy_store(store, signal=signal) is not None


def test_make_entry_rejects_an_unknown_key_directly(signal):
    with pytest.raises(AuditSchemaError, match="outside its schema"):
        make_entry(
            entry_id="e1",
            sequence=1,
            recorded_at=NOW,
            entry_type=AuditEntryType.BLOCK,
            payload={"signal": "x", "reason": "y", "detail": "z", "extra": 1},
            prev_hash="0" * 64,
        )


def test_the_shipped_payloads_are_closed_against_their_own_schemas(signal):
    """Every typed payload produces exactly the declared key set — no more."""
    from cabal_gate.audit import DisarmEntry

    payloads = [
        EvaluateEntry(signal, Outcome.PASS, None, "bar-1.0.0", "clears bar", "demo"),
        BlockEntry(signal, BlockReason.EVIDENCE_STALE, "stale"),
        NominateEntry(signal, "rec-1", "bar-1.0.0", "floor@bar-1.0.0"),
        ArmEntry(signal, "rec-2", "ava", "bar-1.0.0"),
        DisarmEntry(signal, "rec-2", "degraded-live-signal", "gate"),
        SignOffEntry(signal, "rec-3", "owner", 604800, NOW + timedelta(days=7)),
        ReEvaluateEntry(signal, 86_400, Outcome.BLOCK, True),
    ]
    for payload in payloads:
        assert set(payload.payload()) == set(ENTRY_SCHEMAS[payload.entry_type]), payload.entry_type


# ---------------------------------------------------------------------------
# NFR-4: bar-state restoration uses the slice-S1 restore() seam
# ---------------------------------------------------------------------------


def test_restore_bar_registry_rebuilds_the_active_bar_after_a_restart(tmp_path, bound_temporal):
    from cabal_gate.bar import BarRegistry

    derived_window = make_bar(temporal=bound_temporal).derived_window
    active = replace(
        make_bar(derived_window=derived_window, temporal=bound_temporal),
        status=BarStatus.ACTIVE,
        ratified_by="owner",
        ratified_at=datetime(2026, 10, 1),
    )
    restored = restore_bar_registry([active], BarRegistry())

    assert len(restored) == 1
    assert restored[0].version == active.version
    assert restored[0].is_ratified


def test_restore_bar_registry_refuses_two_active_bars(bound_temporal):
    from cabal_gate.bar import BarRegistry, RatificationError

    a = replace(
        make_bar(version="bar-a", temporal=bound_temporal),
        status=BarStatus.ACTIVE,
        ratified_by="owner",
        ratified_at=datetime(2026, 10, 1),
    )
    b = replace(
        make_bar(version="bar-b", temporal=bound_temporal),
        status=BarStatus.ACTIVE,
        ratified_by="owner",
        ratified_at=datetime(2026, 10, 2),
    )
    with pytest.raises(RatificationError, match="already the active bar"):
        restore_bar_registry([a, b], BarRegistry())
