"""Quarantine raw capture store — REQ ayumi-intel-3 (+ REQ-15 edits/tombstones).

Single-writer DuckDB store for live capture rows from untrusted social
sources. Mirrors the repo DuckDB writer conventions of
``src/forex_bot/storage/market_duckdb_writer.py`` (card 8254eefb): a
fcntl file lock (``<db>.lock``) refuses a second writer process, a
``threading.Lock`` serializes in-process writes, and the DuckDB PRIMARY
KEY carries the idempotency key. DB files live under ``data/`` with
workspace-scoped paths (default ``data/intel_capture/raw_capture.duckdb``).

Schema (spec field names verbatim; ``timestamp`` quoted in SQL as it is a
type keyword):

    platform, group_id, message_id, revision, poster_id, poster_name,
    "timestamp" (message time), received_at, raw_text, media_refs (JSON
    array), media_captions (JSON array), media_hashes (JSON array of
    per-media sha256 hex digests), content_hash, edited_of, is_tombstone.

Pinned invariants (spec pin — drift fails review):

- **Idempotency key = (platform, group_id, message_id, revision).** A
  re-insert of an existing key is an explicit no-op with a receipt
  (``status="duplicate_ignored"``). Rows are NEVER updated in place —
  the writer never issues UPDATE against captured content.
- **content_hash is an INTEGRITY CHECK ONLY.** It is always computed by
  the store from (raw_text, media_hashes) — caller-supplied values are
  ignored — and it is never consulted for dedupe. Reposts (same content
  under different message ids) are ALWAYS distinct rows; dedupe never
  merges same-content different-message rows.
- **Edits** (REQ-15): an edit of message X inserts a NEW row with
  ``revision = max(revision) + 1`` and ``edited_of = X``; the original
  row stays byte-intact.
- **Tombstones** (REQ-15): a delete inserts a NEW row with
  ``is_tombstone = TRUE`` at ``revision = max + 1``; tombstone rows
  carry no content and never overwrite anything. Nothing ever overwrites.

Privacy (NFR-4 / threat model): raw_text and poster fields are
quarantine DATA. Log lines carry message keys and aggregate counters
only — poster_id, poster_name, and raw_text are never logged. Nothing in
this module follows links, executes files, or shells out on content.

Readers: a read-only DuckDB connection (see continuity_checker) can only
attach while NO writer session is open — DuckDB holds an exclusive file
lock for the writer connection's whole lifetime, so an open writer
session blocks cross-process readers (IOException: conflicting lock).
The store's fcntl single-writer lock fences writers only; it does not
shield readers. Keep writer sessions short (open → insert → close); the
continuity checker retries briefly and reports exit 1
``reason="lock_contention"`` if a writer session is still open.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, IO, Iterator, Sequence

import duckdb

logger = logging.getLogger("ayumi.intel.capture_store")

DEFAULT_DB_PATH = "data/intel_capture/raw_capture.duckdb"

_RAW_DDL = """
CREATE TABLE IF NOT EXISTS raw_capture (
    platform       VARCHAR    NOT NULL,
    group_id       VARCHAR    NOT NULL,
    message_id     BIGINT     NOT NULL,
    revision       BIGINT     NOT NULL,
    poster_id      VARCHAR,
    poster_name    VARCHAR,
    "timestamp"    TIMESTAMPTZ,
    received_at    TIMESTAMPTZ,
    raw_text       VARCHAR,
    media_refs     VARCHAR,
    media_captions VARCHAR,
    media_hashes   VARCHAR,
    content_hash   VARCHAR    NOT NULL,
    edited_of      BIGINT,
    is_tombstone   BOOLEAN    NOT NULL DEFAULT FALSE,
    PRIMARY KEY (platform, group_id, message_id, revision)
)
"""

_INSERT_SQL = (
    "INSERT INTO raw_capture (platform, group_id, message_id, revision, "
    'poster_id, poster_name, "timestamp", received_at, raw_text, media_refs, '
    "media_captions, media_hashes, content_hash, edited_of, is_tombstone) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

_SELECT_COLS = (
    'platform, group_id, message_id, revision, poster_id, poster_name, '
    '"timestamp", received_at, raw_text, media_refs, media_captions, '
    "media_hashes, content_hash, edited_of, is_tombstone"
)

_SELECT_SQL = f"SELECT {_SELECT_COLS} FROM raw_capture"


class UnknownMessageError(LookupError):
    """Edit/tombstone requested for a message that was never captured."""


def hash_media_bytes(data: bytes) -> str:
    """Per-media integrity digest: lowercase hex sha256 over raw bytes."""
    return hashlib.sha256(data).hexdigest()


def compute_content_hash(raw_text: str | None, media_hashes: Sequence[str]) -> str:
    """Integrity-only content digest over (raw_text, per-media hashes).

    Deterministic over the content tuple; deliberately NOT a dedupe key —
    the store never compares content_hash across rows (see module docstring).
    """
    payload = json.dumps(
        {"raw_text": raw_text, "media_hashes": list(media_hashes)},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _tombstone_hash(platform: str, group_id: str, message_id: int, revision: int) -> str:
    """Integrity digest for a tombstone row (no content to hash)."""
    marker = f"tombstone\x1f{platform}\x1f{group_id}\x1f{message_id}\x1f{revision}"
    return hashlib.sha256(marker.encode("utf-8")).hexdigest()


def _validate_key_fields(
    platform: Any, group_id: Any, message_id: Any, revision: Any
) -> None:
    if not isinstance(platform, str) or not platform.strip():
        raise ValueError("platform must be a non-empty string")
    if not isinstance(group_id, str) or not group_id.strip():
        raise ValueError("group_id must be a non-empty string")
    for name, value in (("message_id", message_id), ("revision", revision)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{name} must be a positive integer (got {value!r})")


@dataclass(frozen=True)
class CapturedMessage:
    """One captured raw row (spec REQ ayumi-intel-3 field set).

    ``content_hash`` is computed by the store at insert time and is not a
    caller field: the store must be the sole authority on integrity digests.
    """

    platform: str
    group_id: str
    message_id: int
    revision: int = 1
    poster_id: str | None = None
    poster_name: str | None = None
    timestamp: datetime | None = None  # spec field 'timestamp': message time
    received_at: datetime | None = None  # store fills UTC-now when unset
    raw_text: str | None = None
    media_refs: list[Any] = field(default_factory=list)
    media_captions: list[Any] = field(default_factory=list)
    media_hashes: list[str] = field(default_factory=list)
    edited_of: int | None = None
    is_tombstone: bool = False
    #: Store-computed integrity digest (REQ-3). NOT caller-writable:
    #: insert_message always recomputes it from (raw_text, media_hashes);
    #: the field exists so fetched rows carry the stored value for
    #: round-trip and integrity verification.
    content_hash: str | None = None

    def __post_init__(self) -> None:
        _validate_key_fields(self.platform, self.group_id, self.message_id, self.revision)
        if self.timestamp is not None and not isinstance(self.timestamp, datetime):
            raise ValueError("timestamp must be a datetime or None")
        if self.received_at is not None and not isinstance(self.received_at, datetime):
            raise ValueError("received_at must be a datetime or None")
        if self.edited_of is not None and self.revision < 2:
            raise ValueError("edited rows must carry revision >= 2 (edited_of set)")
        if self.is_tombstone and self.revision < 2:
            raise ValueError("tombstone rows must carry revision >= 2")

    @property
    def key(self) -> tuple[str, str, int, int]:
        return (self.platform, self.group_id, self.message_id, self.revision)


@dataclass(frozen=True)
class InsertReceipt:
    """Write receipt: ``inserted`` or explicit no-op ``duplicate_ignored``."""

    status: str
    platform: str
    group_id: str
    message_id: int
    revision: int
    content_hash: str

    @property
    def key(self) -> tuple[str, str, int, int]:
        return (self.platform, self.group_id, self.message_id, self.revision)


class RawCaptureStore:
    """Single-writer DuckDB store for quarantine raw capture rows.

    Lock-safety mirrors market_duckdb_writer.py: one connection guarded by
    an in-process ``threading.Lock``; a second process writer (or a second
    instance in the same process) is refused via the fcntl ``<db>.lock``
    file lock. While this writer session is open, DuckDB's own exclusive
    file lock also blocks read-only consumers in other processes until
    close() — keep sessions short (the continuity checker retries
    briefly, then reports lock_contention).
    """

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._lock_path = self.db_path.with_suffix(".lock")
        self._lock_fd: IO[str] | None = None
        self._conn: duckdb.DuckDBPyConnection | None = None
        # Aggregate counters (ops surface; never any content or identities).
        self.rows_inserted = 0
        self.duplicates_ignored = 0
        self.edits_recorded = 0
        self.tombstones_recorded = 0
        self._open()

    # ── lifecycle ─────────────────────────────────────────────────────────

    def _open(self) -> None:
        self._lock_fd = open(self._lock_path, "w")  # noqa: SIM115 — held for process lifetime
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._lock_fd.close()
            self._lock_fd = None
            raise RuntimeError(
                f"another writer holds {self._lock_path} (single-writer contract): {exc}"
            ) from exc
        self._conn = duckdb.connect(str(self.db_path))
        self._conn.execute(_RAW_DDL)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None
            if self._lock_fd is not None:
                try:
                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                finally:
                    self._lock_fd.close()
                    self._lock_fd = None

    def __enter__(self) -> "RawCaptureStore":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    # ── write path ────────────────────────────────────────────────────────

    def insert_message(self, record: CapturedMessage) -> InsertReceipt:
        """Idempotent insert keyed (platform, group_id, message_id, revision).

        - Existing key -> explicit no-op receipt ``duplicate_ignored``; the
          stored row is untouched (byte-intact originals and tombstones).
        - ``content_hash`` is computed here from (raw_text, media_hashes);
          tombstone rows are normalized to content-less rows first.
        """
        record = self._normalize(record)
        content_hash = (
            _tombstone_hash(record.platform, record.group_id, record.message_id, record.revision)
            if record.is_tombstone
            else compute_content_hash(record.raw_text, record.media_hashes)
        )
        with self._lock:
            if self._conn is None:
                raise RuntimeError("raw capture store write after close refused")
            existing = self._conn.execute(
                "SELECT revision FROM raw_capture WHERE platform = ? AND group_id = ? "
                "AND message_id = ? AND revision = ?",
                [record.platform, record.group_id, record.message_id, record.revision],
            ).fetchone()
            if existing is not None:
                self.duplicates_ignored += 1
                logger.info(
                    "duplicate capture key ignored (no-op): platform=%s group=%s message=%s revision=%s",
                    record.platform, record.group_id, record.message_id, record.revision,
                )
                return InsertReceipt(
                    "duplicate_ignored", record.platform, record.group_id,
                    record.message_id, record.revision, content_hash,
                )
            self._conn.execute(
                _INSERT_SQL,
                [
                    record.platform, record.group_id, record.message_id, record.revision,
                    record.poster_id, record.poster_name, record.timestamp, record.received_at,
                    record.raw_text,
                    json.dumps(record.media_refs, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(record.media_captions, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(record.media_hashes, ensure_ascii=False, separators=(",", ":")),
                    content_hash, record.edited_of, record.is_tombstone,
                ],
            )
            self.rows_inserted += 1
            if record.is_tombstone:
                self.tombstones_recorded += 1
            elif record.edited_of is not None:
                self.edits_recorded += 1
            logger.info(
                "capture row inserted: platform=%s group=%s message=%s revision=%s tombstone=%s",
                record.platform, record.group_id, record.message_id,
                record.revision, record.is_tombstone,
            )
            return InsertReceipt(
                "inserted", record.platform, record.group_id,
                record.message_id, record.revision, content_hash,
            )

    def apply_edit(
        self,
        platform: str,
        group_id: str,
        message_id: int,
        *,
        raw_text: str | None = None,
        media_refs: list[Any] | None = None,
        media_captions: list[Any] | None = None,
        media_hashes: list[str] | None = None,
        poster_id: str | None = None,
        poster_name: str | None = None,
        timestamp: datetime | None = None,
    ) -> InsertReceipt:
        """Edit of message X (REQ-15): NEW row revision=max+1, edited_of=X.

        Unspecified fields carry forward from the latest captured revision
        (poster attribution and message time persist across edits). The
        original row is never touched. Raises UnknownMessageError when the
        message was never captured (capture row before analysis).
        """
        latest = self._latest_row(platform, group_id, message_id)
        if latest is None:
            raise UnknownMessageError(
                f"edit refused: no captured row for {platform}/{group_id}/{message_id}"
            )
        edit = CapturedMessage(
            platform=platform,
            group_id=group_id,
            message_id=message_id,
            revision=latest.revision + 1,
            poster_id=poster_id if poster_id is not None else latest.poster_id,
            poster_name=poster_name if poster_name is not None else latest.poster_name,
            timestamp=timestamp if timestamp is not None else latest.timestamp,
            raw_text=raw_text if raw_text is not None else latest.raw_text,
            media_refs=list(media_refs) if media_refs is not None else list(latest.media_refs),
            media_captions=list(media_captions) if media_captions is not None else list(latest.media_captions),
            media_hashes=list(media_hashes) if media_hashes is not None else list(latest.media_hashes),
            edited_of=message_id,
            is_tombstone=False,
        )
        return self.insert_message(edit)

    def record_delete(
        self,
        platform: str,
        group_id: str,
        message_id: int,
        *,
        timestamp: datetime | None = None,
    ) -> InsertReceipt:
        """Tombstone for a deleted message (REQ-15): NEW row, never overwrite.

        The tombstone row is content-less (raw_text/media/poster all NULL)
        with its own integrity digest keyed to the revision. Raises
        UnknownMessageError when the message was never captured.
        """
        latest = self._latest_row(platform, group_id, message_id)
        if latest is None:
            raise UnknownMessageError(
                f"tombstone refused: no captured row for {platform}/{group_id}/{message_id}"
            )
        tombstone = CapturedMessage(
            platform=platform,
            group_id=group_id,
            message_id=message_id,
            revision=latest.revision + 1,
            timestamp=timestamp if timestamp is not None else latest.timestamp,
            is_tombstone=True,
        )
        return self.insert_message(tombstone)

    # ── read path ─────────────────────────────────────────────────────────

    def fetch_revisions(
        self, platform: str, group_id: str, message_id: int
    ) -> list[CapturedMessage]:
        """All revisions of one message, ordered by revision.

        Reads are consistent snapshots; the single-writer contract means
        only this process mutates the store (external readers should use
        their own read-only connection, see continuity_checker).
        """
        conn = self._require_conn()
        rows = conn.execute(
            _SELECT_SQL + " WHERE platform = ? AND group_id = ? AND message_id = ?"
            " ORDER BY revision",
            [platform, group_id, message_id],
        ).fetchall()
        return [_row_to_message(r) for r in rows]

    def iter_all(self) -> Iterator[CapturedMessage]:
        """Iterate every stored row in deterministic key order."""
        conn = self._require_conn()
        rows = conn.execute(
            _SELECT_SQL + " ORDER BY platform, group_id, message_id, revision"
        ).fetchall()
        for row in rows:
            yield _row_to_message(row)

    def count_messages(self, platform: str, group_id: str) -> int:
        """Distinct base messages captured for one group (not revisions)."""
        conn = self._require_conn()
        row = conn.execute(
            "SELECT COUNT(DISTINCT message_id) FROM raw_capture "
            "WHERE platform = ? AND group_id = ?",
            [platform, group_id],
        ).fetchone()
        return int(row[0]) if row else 0

    def verify_integrity(self) -> list[dict[str, Any]]:
        """Recompute content_hash for every row; return violations.

        Integrity check ONLY (spec pin): this compares each row against its
        own recorded digest — it never compares rows to each other.
        """
        conn = self._require_conn()
        violations: list[dict[str, Any]] = []
        for row in conn.execute(
            _SELECT_SQL + " ORDER BY platform, group_id, message_id, revision"
        ).fetchall():
            msg = _row_to_message(row)
            expected = (
                _tombstone_hash(msg.platform, msg.group_id, msg.message_id, msg.revision)
                if msg.is_tombstone
                else compute_content_hash(msg.raw_text, msg.media_hashes)
            )
            if expected != msg.content_hash:
                violations.append(
                    {
                        "platform": msg.platform,
                        "group_id": msg.group_id,
                        "message_id": msg.message_id,
                        "revision": msg.revision,
                        "stored": msg.content_hash,
                        "expected": expected,
                    }
                )
        logger.info(
            "integrity check: violations=%d (aggregate only)", len(violations)
        )
        return violations

    # ── internals ─────────────────────────────────────────────────────────

    def _require_conn(self) -> duckdb.DuckDBPyConnection:
        if self._conn is None:
            raise RuntimeError("raw capture store is closed")
        return self._conn

    def _latest_row(
        self, platform: str, group_id: str, message_id: int
    ) -> CapturedMessage | None:
        conn = self._require_conn()
        row = conn.execute(
            _SELECT_SQL + " WHERE platform = ? AND group_id = ? AND message_id = ?"
            " ORDER BY revision DESC LIMIT 1",
            [platform, group_id, message_id],
        ).fetchone()
        return _row_to_message(row) if row else None

    def _normalize(self, record: CapturedMessage) -> CapturedMessage:
        if record.is_tombstone:
            # Tombstones are content-less by construction (never overwrite,
            # never carry deleted content forward).
            record = replace(
                record,
                raw_text=None,
                media_refs=[],
                media_captions=[],
                media_hashes=[],
                poster_id=None,
                poster_name=None,
                edited_of=None,
            )
        if record.received_at is None:
            record = replace(record, received_at=datetime.now(timezone.utc))
        return record


def _row_to_message(row: tuple) -> CapturedMessage:
    (
        platform, group_id, message_id, revision, poster_id, poster_name,
        timestamp, received_at, raw_text, media_refs, media_captions,
        media_hashes, content_hash, edited_of, is_tombstone,
    ) = row
    return CapturedMessage(
        platform=platform,
        group_id=group_id,
        message_id=int(message_id),
        revision=int(revision),
        poster_id=poster_id,
        poster_name=poster_name,
        timestamp=timestamp,
        received_at=received_at,
        raw_text=raw_text,
        media_refs=json.loads(media_refs) if media_refs else [],
        media_captions=json.loads(media_captions) if media_captions else [],
        media_hashes=json.loads(media_hashes) if media_hashes else [],
        edited_of=int(edited_of) if edited_of is not None else None,
        is_tombstone=bool(is_tombstone),
        content_hash=content_hash,
    )
