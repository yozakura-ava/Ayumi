"""Targeted tests — quarantine raw capture store (card 68d3ecee; AC1, AC2, AC3).

Covers: full REQ-3 schema round-trip; idempotency key no-op with receipt;
edit-row keying (revision+1, edited_of, original byte-intact); tombstones
never overwrite; content_hash integrity-only with reposts always distinct
rows; single-writer lock contract.
"""

import json
from datetime import datetime, timezone

import pytest

from intel_capture.capture_store import (
    CapturedMessage,
    RawCaptureStore,
    UnknownMessageError,
    compute_content_hash,
    hash_media_bytes,
)

MSG_TS = datetime(2026, 11, 17, 12, 0, 0, tzinfo=timezone.utc)
RECV_TS = datetime(2026, 11, 17, 12, 0, 1, tzinfo=timezone.utc)


def make_msg(message_id: int = 1, **over) -> CapturedMessage:
    fields = dict(
        platform="telegram",
        group_id="g-1",
        message_id=message_id,
        poster_id="poster-42",
        poster_name="Quarantine Poster",
        timestamp=MSG_TS,
        received_at=RECV_TS,
        raw_text="entry BTC 100k, tp 110k",
        media_refs=[{"kind": "photo", "file_id": "f-1"}],
        media_captions=["chart caption"],
        media_hashes=["deadbeef"],
    )
    fields.update(over)
    return CapturedMessage(**fields)


def row_tuple(m: CapturedMessage) -> tuple:
    """Full-column tuple — the 'byte-intact' comparator (every field)."""
    return (
        m.platform, m.group_id, m.message_id, m.revision, m.poster_id,
        m.poster_name, m.timestamp, m.received_at, m.raw_text, m.media_refs,
        m.media_captions, m.media_hashes, m.content_hash, m.edited_of,
        m.is_tombstone,
    )


@pytest.fixture()
def store(tmp_path):
    s = RawCaptureStore(tmp_path / "raw_capture.duckdb")
    yield s
    s.close()


# ── AC1: schema round-trip, every column ──────────────────────────────────


def test_ac1_schema_round_trip_every_column(store):
    receipt = store.insert_message(make_msg(1))
    assert receipt.status == "inserted"

    rows = store.fetch_revisions("telegram", "g-1", 1)
    assert len(rows) == 1
    got = rows[0]
    assert got.platform == "telegram"
    assert got.group_id == "g-1"
    assert got.message_id == 1
    assert got.revision == 1
    assert got.poster_id == "poster-42"
    assert got.poster_name == "Quarantine Poster"
    assert got.timestamp == MSG_TS
    assert got.received_at == RECV_TS
    assert got.raw_text == "entry BTC 100k, tp 110k"
    assert got.media_refs == [{"kind": "photo", "file_id": "f-1"}]
    assert got.media_captions == ["chart caption"]
    assert got.media_hashes == ["deadbeef"]
    assert got.content_hash == compute_content_hash(
        "entry BTC 100k, tp 110k", ["deadbeef"]
    )
    assert got.edited_of is None
    assert got.is_tombstone is False


def test_ac1_received_at_defaults_to_store_utc_now(store):
    before = datetime.now(timezone.utc)
    store.insert_message(make_msg(7, received_at=None))
    got = store.fetch_revisions("telegram", "g-1", 7)[0]
    after = datetime.now(timezone.utc)
    assert got.received_at.tzinfo is not None
    assert before <= got.received_at <= after


# ── AC2: idempotency key + edit-row keying ────────────────────────────────


def test_ac2_duplicate_key_is_noop_with_receipt(store):
    first = store.insert_message(make_msg(1))
    assert first.status == "inserted"
    before = row_tuple(store.fetch_revisions("telegram", "g-1", 1)[0])

    second = store.insert_message(make_msg(1))
    assert second.status == "duplicate_ignored"
    assert second.key == first.key

    rows = store.fetch_revisions("telegram", "g-1", 1)
    assert len(rows) == 1
    assert row_tuple(rows[0]) == before  # stored row untouched by the no-op


def test_ac2_edit_creates_new_row_original_byte_intact(store):
    store.insert_message(make_msg(1))
    before = row_tuple(store.fetch_revisions("telegram", "g-1", 1)[0])

    receipt = store.apply_edit(
        "telegram", "g-1", 1, raw_text="EDITED text", media_hashes=["ff00"]
    )
    assert receipt.status == "inserted"
    assert receipt.revision == 2

    rows = store.fetch_revisions("telegram", "g-1", 1)
    assert [r.revision for r in rows] == [1, 2]
    assert rows[1].edited_of == 1
    assert rows[1].raw_text == "EDITED text"
    assert rows[1].media_hashes == ["ff00"]
    assert rows[1].poster_id == "poster-42"  # attribution carries forward
    assert row_tuple(rows[0]) == before      # original byte-intact


def test_ac2_tombstone_never_overwrites(store):
    store.insert_message(make_msg(1))
    before = row_tuple(store.fetch_revisions("telegram", "g-1", 1)[0])

    receipt = store.record_delete("telegram", "g-1", 1)
    assert receipt.status == "inserted"

    rows = store.fetch_revisions("telegram", "g-1", 1)
    assert [r.revision for r in rows] == [1, 2]
    tomb = rows[1]
    assert tomb.is_tombstone is True
    assert tomb.raw_text is None
    assert tomb.media_refs == [] and tomb.media_hashes == []
    assert tomb.poster_id is None and tomb.poster_name is None
    assert tomb.edited_of is None
    assert tomb.content_hash != before[12]
    assert row_tuple(rows[0]) == before  # original intact

    # Overwrite attempts on either row are explicit no-ops.
    assert store.insert_message(make_msg(1)).status == "duplicate_ignored"
    rewrite_tomb = store.insert_message(
        make_msg(1, revision=2, is_tombstone=True, raw_text=None,
                 poster_id=None, poster_name=None, media_refs=[],
                 media_captions=[], media_hashes=[])
    )
    assert rewrite_tomb.status == "duplicate_ignored"
    rows_after = store.fetch_revisions("telegram", "g-1", 1)
    assert [row_tuple(r) for r in rows_after] == [row_tuple(r) for r in rows]


def test_ac2_edit_and_tombstone_refuse_unknown_messages(store):
    with pytest.raises(UnknownMessageError):
        store.apply_edit("telegram", "g-1", 99, raw_text="ghost")
    with pytest.raises(UnknownMessageError):
        store.record_delete("telegram", "g-1", 99)


def test_ac2_key_field_validation(store):
    base = dict(platform="telegram", group_id="g-1", message_id=1)
    for overrides in (
        {"platform": ""},
        {"group_id": ""},
        {"message_id": 0},
        {"message_id": True},
        {"message_id": "1"},
        {"revision": 0},
    ):
        with pytest.raises(ValueError):
            CapturedMessage(**{**base, **overrides})


# ── AC3: content_hash integrity-only, reposts distinct ────────────────────


def test_ac3_same_content_different_messages_stay_distinct_rows(store):
    a = store.insert_message(make_msg(1, raw_text="same text", media_hashes=[]))
    b = store.insert_message(make_msg(2, raw_text="same text", media_hashes=[]))
    assert a.status == "inserted" and b.status == "inserted"

    r1 = store.fetch_revisions("telegram", "g-1", 1)[0]
    r2 = store.fetch_revisions("telegram", "g-1", 2)[0]
    # Integrity-only: identical content yields identical digests...
    assert r1.content_hash == r2.content_hash
    # ...but dedupe NEVER merges: two distinct keys, two distinct rows.
    assert r1.key != r2.key
    assert store.count_messages("telegram", "g-1") == 2
    assert len(list(store.iter_all())) == 2
    assert store.verify_integrity() == []


def test_ac3_integrity_check_detects_tampering(store):
    store.insert_message(make_msg(1))
    assert store.verify_integrity() == []
    # Simulate at-rest corruption of raw_text (digest no longer matches).
    store._conn.execute(
        "UPDATE raw_capture SET raw_text = 'tampered' WHERE message_id = 1"
    )
    violations = store.verify_integrity()
    assert len(violations) == 1
    v = violations[0]
    assert (v["platform"], v["group_id"], v["message_id"], v["revision"]) == (
        "telegram", "g-1", 1, 1,
    )
    assert v["stored"] != v["expected"]


def test_ac3_content_hash_helpers_deterministic_and_sensitive():
    assert hash_media_bytes(b"abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    h1 = compute_content_hash("x", ["m1"])
    assert h1 == compute_content_hash("x", ["m1"])          # deterministic
    assert h1 != compute_content_hash("y", ["m1"])          # text-sensitive
    assert h1 != compute_content_hash("x", ["m2"])          # media-sensitive


# ── lock-safety (repo DuckDB writer convention) ───────────────────────────


def test_single_writer_contract_refuses_second_instance(store):
    with pytest.raises(RuntimeError, match="single-writer contract"):
        RawCaptureStore(store.db_path)
