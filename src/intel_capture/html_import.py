"""Telegram Desktop HTML export backfill import — REQ ayumi-intel-4 (S1-A3).

Parses ``messages*.html`` from a Telegram Desktop export directory into the
A2 quarantine raw store (``intel_capture.capture_store.RawCaptureStore``),
exclusively through the reader-sandbox write path
(``intel_capture.sandbox.ReaderSandbox.open_store``).

Semantics (card bfbef631):

- **One row per message element.** Idempotency key is the store's
  ``(platform, group_id, message_id, revision)``; a second full import
  produces zero new rows (every insert returns ``duplicate_ignored``).
- **Reposts/forwards are ALWAYS distinct rows** — a forwarded message is
  stored under its own message_id with its content and a structured
  ``{"type": "forwarded_from", ...}`` provenance ref in ``media_refs``;
  nothing is ever merged on content.
- **Captions**: when a message carries media plus text, the text is
  captured in ``media_captions`` (as well as ``raw_text``).
- **Edits**: the HTML export carries at most one state per message id.
  If the same message_id appears more than once across the export's
  pages, the later occurrence is imported as an edit revision row
  (``store.apply_edit``, revision = max+1, ``edited_of`` set; the
  original row stays byte-intact).
- **Media**: each photo with an exported file is copied into the sandbox
  (workspace-scoped), sha256-hashed per media, and recorded as a
  ``media_refs`` entry ``{"type": "photo", "file", "sha256", "bytes"}``
  with the matching ``media_hashes`` entry. Media that is absent from
  the export (stickers/animations/videos/audio "Not included", polls
  carry no files) or exceeds ``MEDIA_CAP_BYTES`` becomes a marked gap
  ref ``{"type": "gap", "reason": "absent"|"oversized", ...}`` — never
  silently dropped.

Untrusted-content posture: the export is parsed as DATA only. The parser
never follows links, never executes scripts, and never shells out on
content; the only file reads outside the HTML pages are the photo files
the export itself references under ``photos/``. Log lines carry message
keys and aggregate counters only — poster identities, message bodies,
and media names are never logged. Nothing is ever imported into git.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from intel_capture.capture_store import CapturedMessage, RawCaptureStore
from intel_capture.sandbox import DEFAULT_SANDBOX_ROOT, READER_CONTEXT, ReaderSandbox

logger = logging.getLogger("ayumi.intel.html_import")

#: Photos above this size are recorded as marked ``oversized`` gaps.
MEDIA_CAP_BYTES = 10 * 1024 * 1024

PLATFORM = "telegram"

_DATE_RE = re.compile(
    r"(\d{2})\.(\d{2})\.(\d{4}) (\d{2}):(\d{2}):(\d{2}) UTC([+-])(\d{2}):(\d{2})"
)

_MESSAGE_ID_RE = re.compile(r"^message(-?\d+)$")


def parse_export_date(title: str | None) -> datetime | None:
    """Parse an export date-title like ``24.10.2025 12:28:26 UTC-05:00``.

    Returns an aware UTC datetime (export titles carry a fixed UTC
    offset), or None when the string does not match the export format.
    """
    if not title:
        return None
    m = _DATE_RE.search(title)
    if m is None:
        return None
    day, month, year, hh, mm, ss, sign, oh, om = m.groups()
    offset_minutes = (int(oh) * 60 + int(om)) * (1 if sign == "+" else -1)
    naive = datetime(
        int(year), int(month), int(day), int(hh), int(mm), int(ss),
        tzinfo=timezone.utc,
    )
    return naive - timedelta(minutes=offset_minutes)


@dataclass
class ParsedMessage:
    """One message element parsed out of the export HTML (DATA only)."""

    message_id: int
    timestamp: datetime | None = None
    poster_name: str | None = None
    raw_text: str | None = None
    forwarded_from_name: str | None = None
    forwarded_date: datetime | None = None
    media_refs: list[dict[str, Any]] = field(default_factory=list)
    media_captions: list[str] = field(default_factory=list)
    is_forward: bool = False

    @property
    def has_media(self) -> bool:
        return any(ref.get("type") not in ("forwarded_from",) for ref in self.media_refs)


class _ExportParser(HTMLParser):
    """Streaming parser for Telegram Desktop ``messages*.html`` pages.

    Tracks the div stack. Captures ``from_name`` text, date titles (from
    the ``title`` attribute of date elements), ``text`` bodies (``<br>``
    → newline, all other tags stripped to text), and media elements
    (photo anchors, gap-media blocks, polls). Scripts are never executed
    and hrefs are ignored except for ``photos/`` file references.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.messages: list[ParsedMessage] = []
        self.chat_title: str | None = None
        self._div_stack: list[dict[str, Any]] = []
        self._cur: ParsedMessage | None = None
        self._last_poster: str | None = None
        self._capture_kind: str | None = None  # "text" | "from_name"
        self._buf: list[str] = []
        self._in_forwarded_body = False
        self._saw_forward_from = False

    # ── helpers ───────────────────────────────────────────────────────────

    @staticmethod
    def _classes(attrs: dict[str, str | None]) -> list[str]:
        return (attrs.get("class") or "").split()

    @staticmethod
    def _joined(attrs: dict[str, str | None]) -> str:
        return attrs.get("class") or ""

    # ── HTMLParser hooks ──────────────────────────────────────────────────

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if self._div_stack is not None and self._skipping:
            if tag == "div":
                self._skip_depth += 1
            return
        if tag == "div":
            joined = self._joined(a)
            cls = self._classes(a)
            if "message" in cls and "service" in cls and "message" == cls[0]:
                self._skipping = True
                self._skip_depth = 1
                return
            raw_id = a.get("id") or ""
            m = _MESSAGE_ID_RE.match(raw_id)
            if m and "message" in cls and "default" in cls:
                self._cur = ParsedMessage(message_id=int(m.group(1)))
                self._in_forwarded_body = False
                self._saw_forward_from = False
                self._div_stack.append({"id": self._cur.message_id, "cls": joined})
                return
            self._div_stack.append({"id": None, "cls": joined})
            if self._cur is None:
                if "text bold" in joined and self.chat_title is None:
                    self._title_capture = True
                    self._title_buf = []
                return
            if "forwarded" in cls and "body" in cls:
                self._in_forwarded_body = True
                self._saw_forward_from = False
                self._cur.is_forward = True
            elif "from_name" in cls:
                self._capture_kind = "from_name"
                self._buf = []
            elif "text" in cls and "pull_right" not in cls and "bold" not in cls:
                self._capture_kind = "text"
                self._buf = []
            elif "pull_right" in cls and "date" in cls:
                parsed = parse_export_date(a.get("title"))
                if parsed is not None:
                    if self._in_forwarded_body and self._saw_forward_from:
                        self._cur.forwarded_date = parsed
                    elif not self._in_forwarded_body:
                        self._cur.timestamp = parsed
            elif "media_poll" in cls:
                self._cur.media_refs.append({"type": "poll"})
                self._poll_depth = len(self._div_stack)
            elif "media clearfix" in joined and "media_photo" in cls:
                self._cur.media_refs.append(
                    {"type": "gap", "reason": "absent", "media_kind": "photo"}
                )
            elif "media clearfix" in joined and "media_video" in cls:
                self._cur.media_refs.append(
                    {"type": "gap", "reason": "absent", "media_kind": "animation_or_video"}
                )
            elif "media clearfix" in joined and "media_audio_file" in cls:
                self._cur.media_refs.append(
                    {"type": "gap", "reason": "absent", "media_kind": "audio"}
                )
            return
        # non-div tags
        if self._cur is None:
            return
        if tag == "br":
            if self._capture_kind == "text":
                self._buf.append("\n")
            return
        if tag == "a":
            href = a.get("href") or ""
            cls = self._classes(a)
            if href.startswith("photos/") and (
                "photo_wrap" in cls or "media_photo" in cls
            ):
                self._cur.media_refs.append({"type": "photo", "file": href})
            return
        if tag == "span" and self._capture_kind == "from_name" and self._in_forwarded_body:
            cls = self._classes(a)
            if "date" in cls and "details" in cls:
                parsed = parse_export_date(a.get("title"))
                if parsed is not None and not self._saw_forward_from:
                    self._pending_forward_date = parsed
                # the visible date text inside the span is not part of the name
                self._in_date_span = True

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # type: ignore[override]
        # Telegram exports never self-close <div/>; ignoring div here keeps
        # the div stack from desyncing on malformed input.
        if tag == "div":
            return
        self.handle_starttag(tag, attrs)

    def handle_data(self, data: str) -> None:
        if self._skipping:
            return
        if self._in_date_span:
            return
        if getattr(self, "_title_capture", False):
            self._title_buf.append(data)
            return
        if self._capture_kind:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._skipping:
            if tag == "div":
                self._skip_depth -= 1
                if self._skip_depth == 0:
                    self._skipping = False
            return
        if tag == "div":
            self._close_div()
        elif tag == "span":
            if self._in_date_span:
                self._in_date_span = False
            if (
                self._capture_kind == "from_name"
                and self._in_forwarded_body
                and self._pending_forward_date is not None
            ):
                if not self._saw_forward_from:
                    self._cur_forward_date_pending = self._pending_forward_date
                self._pending_forward_date = None

    # ── div close handling ────────────────────────────────────────────────

    def _close_div(self) -> None:
        if not self._div_stack:
            return
        frame = self._div_stack.pop()
        cur = self._cur
        if getattr(self, "_title_capture", False) and cur is None:
            self.chat_title = "".join(self._title_buf).strip() or None
            self._title_capture = False
            self._title_buf = []
        if cur is not None and frame.get("id") == cur.message_id:
            self._finalize_message(cur)
            return
        if cur is None:
            if self._capture_kind:
                self._capture_kind = None
                self._buf = []
            return
        joined = frame.get("cls") or ""
        if self._capture_kind == "from_name":
            name = self._flush()
            if name:
                if self._in_forwarded_body and not self._saw_forward_from:
                    cur.forwarded_from_name = name
                    cur.forwarded_date = getattr(
                        self, "_cur_forward_date_pending", None
                    ) or cur.forwarded_date
                    self._saw_forward_from = True
                    self._cur_forward_date_pending = None
                elif cur.poster_name is None:
                    cur.poster_name = name
                self._last_poster = cur.poster_name or self._last_poster
        elif self._capture_kind == "text":
            text = self._flush()
            if text:
                if self._in_forwarded_body:
                    cur.raw_text = text
                elif cur.raw_text is None:
                    cur.raw_text = text
                    if cur.has_media:
                        cur.media_captions.append(text)
                else:
                    cur.raw_text += "\n" + text
        if self._poll_depth and len(self._div_stack) < self._poll_depth:
            self._poll_depth = 0
        if "forwarded" in joined and "body" in joined:
            self._in_forwarded_body = False

    def _finalize_message(self, cur: ParsedMessage) -> None:
        if cur.is_forward and cur.forwarded_from_name:
            cur.media_refs.insert(
                0,
                {
                    "type": "forwarded_from",
                    "from_name": cur.forwarded_from_name,
                    "date": cur.forwarded_date.isoformat() if cur.forwarded_date else None,
                },
            )
        if cur.poster_name is None:
            cur.poster_name = self._last_poster
        else:
            self._last_poster = cur.poster_name
        self.messages.append(cur)
        self._cur = None
        self._in_forwarded_body = False
        self._saw_forward_from = False
        self._capture_kind = None
        self._buf = []

    def _flush(self) -> str:
        text = "".join(self._buf).strip()
        self._capture_kind = None
        self._buf = []
        return text

    # extra state defaults (set in __init__ for clarity)
    _skipping = False
    _skip_depth = 0
    _title_capture = False
    _title_buf: list[str] = []
    _poll_depth = 0
    _in_date_span = False
    _pending_forward_date: datetime | None = None
    _cur_forward_date_pending: datetime | None = None


def parse_pages(export_dir: str | Path) -> tuple[list[ParsedMessage], str | None]:
    """Parse every ``messages*.html`` page in the export directory.

    Returns (messages in document order, chat title). Service/system
    elements are skipped. Duplicate message_ids across pages are kept —
    the importer resolves them as edit revisions.
    """
    export = Path(export_dir)
    pages = sorted(export.glob("messages*.html"))
    if not pages:
        raise FileNotFoundError(f"no messages*.html pages under {export}")
    parser = _ExportParser()
    for page in pages:
        # Bytes in, text decoded for the parser: no link is ever followed,
        # no script executed — export content is DATA only.
        parser.feed(page.read_bytes().decode("utf-8", errors="replace"))
        parser.close()
    return parser.messages, parser.chat_title


def _import_parsed(
    messages: list[ParsedMessage],
    *,
    platform: str,
    group_id: str,
    export_dir: Path,
    store: RawCaptureStore,
    sandbox: ReaderSandbox,
    media_cap_bytes: int = MEDIA_CAP_BYTES,
) -> dict[str, int]:
    """Resolve parsed messages into store rows via the sandbox write path."""
    counts = {
        "rows": 0,
        "new_rows": 0,
        "duplicates_ignored": 0,
        "forwards": 0,
        "edits": 0,
        "media_refs": 0,
        "media_hashed": 0,
        "gaps": 0,
        "captions": 0,
    }
    seen: set[int] = set()
    for msg in messages:
        counts["rows"] += 1
        media_refs: list[Any] = []
        media_hashes: list[str] = []
        for ref in msg.media_refs:
            if ref.get("type") == "photo":
                rel_file = ref["file"]
                src = (export_dir / rel_file).resolve()
                if not src.is_file():
                    media_refs.append({"type": "gap", "reason": "absent", "file": rel_file})
                    counts["gaps"] += 1
                    continue
                size = src.stat().st_size
                if size > media_cap_bytes:
                    media_refs.append(
                        {
                            "type": "gap",
                            "reason": "oversized",
                            "file": rel_file,
                            "bytes": size,
                            "cap_bytes": media_cap_bytes,
                        }
                    )
                    counts["gaps"] += 1
                    continue
                data = src.read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                sandbox.write_bytes(f"photos/{src.name}", data)
                media_refs.append(
                    {
                        "type": "photo",
                        "file": f"photos/{src.name}",
                        "sha256": digest,
                        "bytes": size,
                    }
                )
                media_hashes.append(digest)
                counts["media_hashed"] += 1
            else:
                media_refs.append(ref)
                if ref.get("type") == "gap":
                    counts["gaps"] += 1
        counts["media_refs"] += len(media_refs)
        counts["captions"] += len(msg.media_captions)
        if msg.is_forward:
            counts["forwards"] += 1
        if msg.message_id in seen:
            # Re-encountered id: if it carries an actual state change vs the
            # latest stored revision → edit; identical state → duplicate skip.
            # This keeps re-import idempotent even when the export itself
            # re-exports an edited message id (no spurious revision rows).
            existing = store.fetch_revisions(platform, group_id, msg.message_id)
            latest = existing[-1] if existing else None
            parsed_state = (
                msg.raw_text,
                list(media_refs),
                list(msg.media_captions),
                list(media_hashes),
                msg.poster_name,
                msg.timestamp,
            )
            latest_state = (
                latest.raw_text,
                list(latest.media_refs),
                list(latest.media_captions),
                list(latest.media_hashes),
                latest.poster_name,
                latest.timestamp,
            ) if latest is not None else None
            if latest_state == parsed_state:
                counts["duplicates_ignored"] += 1
                continue
            store.apply_edit(
                platform,
                group_id,
                msg.message_id,
                raw_text=msg.raw_text,
                media_refs=media_refs,
                media_captions=list(msg.media_captions),
                media_hashes=media_hashes,
                poster_name=msg.poster_name,
                timestamp=msg.timestamp,
            )
            counts["edits"] += 1
            continue
        seen.add(msg.message_id)
        record = CapturedMessage(
            platform=platform,
            group_id=group_id,
            message_id=msg.message_id,
            poster_name=msg.poster_name,
            timestamp=msg.timestamp,
            raw_text=msg.raw_text,
            media_refs=media_refs,
            media_captions=list(msg.media_captions),
            media_hashes=media_hashes,
        )
        receipt = store.insert_message(record)
        if receipt.status == "inserted":
            counts["new_rows"] += 1
        else:
            counts["duplicates_ignored"] += 1
    return counts


def import_export(
    export_dir: str | Path,
    *,
    sandbox_root: str | Path = DEFAULT_SANDBOX_ROOT,
    db_relpath: str | Path = "raw_capture.duckdb",
    group_id: str = "telespunkies",
    platform: str = PLATFORM,
    media_cap_bytes: int = MEDIA_CAP_BYTES,
) -> dict[str, Any]:
    """Full backfill import of a Telegram Desktop export into the A2 store.

    Idempotent: re-running over the same export and sandbox yields zero
    new rows. Returns an aggregate report (no message content, no poster
    identities).
    """
    export = Path(export_dir)
    messages, title = parse_pages(export)
    sandbox = ReaderSandbox(sandbox_root, context=READER_CONTEXT)
    with sandbox.open_store(db_relpath) as store:
        counts = _import_parsed(
            messages,
            platform=platform,
            group_id=group_id,
            export_dir=export,
            store=store,
            sandbox=sandbox,
            media_cap_bytes=media_cap_bytes,
        )
        violations = store.verify_integrity()
    report = {
        "export_dir": str(export),
        "chat_title": title,
        "group_id": group_id,
        "platform": platform,
        "parsed_messages": len(messages),
        "integrity_violations": len(violations),
        **counts,
    }
    logger.info(
        "html import done: parsed=%d rows=%d new=%d dup=%d forwards=%d "
        "edits=%d media_refs=%d hashed=%d gaps=%d captions=%d "
        "integrity_violations=%d",
        report["parsed_messages"], counts["rows"], counts["new_rows"],
        counts["duplicates_ignored"], counts["forwards"], counts["edits"],
        counts["media_refs"], counts["media_hashed"], counts["gaps"],
        counts["captions"], len(violations),
    )
    return report


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(description="Telegram HTML export backfill import (A3)")
    p.add_argument("export_dir")
    p.add_argument("--sandbox-root", default=DEFAULT_SANDBOX_ROOT)
    p.add_argument("--db", default="raw_capture.duckdb")
    p.add_argument("--group-id", default="telespunkies")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    report = import_export(
        args.export_dir,
        sandbox_root=args.sandbox_root,
        db_relpath=args.db,
        group_id=args.group_id,
    )
    for k, v in report.items():
        print(f"{k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
