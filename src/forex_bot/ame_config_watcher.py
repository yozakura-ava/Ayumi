"""AME ConfigWatcher — atomic-rename watched-config apply loop (REQ AME-3).

Slice B hot-apply half of the ADR-2 watcher: poll the watched yaml
(mtime-safe full read + content hash), classify the change, apply to the
SlotTable. The drop protocol is atomic-rename (``os.replace``), so a
concurrent read always observes either the complete old or complete new
file — the watcher never parses a partial drop.

Apply policy (card 4a5adf0f):
- unchanged content hash            -> no action (not even a journal entry)
- identity-equal content (e.g. a comment-only edit) -> strict no-op,
  journaled, slot state untouched
- valid new content                 -> applied, journaled, latency measured
- never-apply / invalid content     -> LOUD error + journaled reject, the
  last-good config keeps running untouched
- file momentarily unreadable       -> warning once, last-good keeps running

The watcher owns no session references: applies never restart the engine
(session id stability is structural, REQ AME-3).
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import yaml

import ame_slots as aslots

logger = logging.getLogger("ayumi.ame.config_watcher")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_watched_doc(path: Path | str):
    """Read + parse a watched yaml file (full read — atomic-rename safe)."""
    data = Path(path).read_bytes()
    doc = yaml.safe_load(data)
    if not isinstance(doc, dict):
        raise aslots.SlotConfigError(
            f"watched config {path} must parse to a mapping, got {type(doc).__name__}"
        )
    return doc


class ApplyJournal:
    """Bounded in-memory journal of hot-apply decisions (status-visible)."""

    def __init__(self, maxlen: int = 50) -> None:
        self._entries: deque[dict] = deque(maxlen=maxlen)

    def record(self, kind: str, detail: str) -> dict:
        entry = {"ts": utc_now_iso(), "kind": kind, "detail": detail}
        self._entries.append(entry)
        logger.info("[AME Config] journal %s: %s", kind, detail)
        return entry

    def snapshot(self) -> list[dict]:
        return list(self._entries)


class ConfigWatcher:
    """Poll-apply loop for the watched slot manifest (REQ AME-3)."""

    def __init__(
        self,
        config_path: Path | str,
        table: "aslots.SlotTable",
        *,
        poll_interval: float = 2.0,
        journal: ApplyJournal | None = None,
        boot_content_hash: str | None = None,
    ) -> None:
        self._path = Path(config_path)
        self._table = table
        self._poll_interval = poll_interval
        self._journal = journal or ApplyJournal()
        # Hash of the manifest content boot already applied (echo gate): the
        # first poll sighting of THAT content is an echo, not an apply. When
        # boot ran with NO manifest, this stays None — the first drop to
        # arrive is a real apply (S6 drop-later admission path).
        self._boot_hash = boot_content_hash
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_seen_hash: str | None = None
        self._last_good_hash: str | None = None
        self._polls = 0
        self._applies = 0
        self._rejections = 0
        self._last_apply_latency_ms: float | None = None
        self._last_error: str | None = None
        self._missing_warned = False

    # ── lifecycle ─────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, name="ame-config-watcher", daemon=True
        )
        self._thread.start()
        logger.info(
            "[AME Config] watcher started path=%s poll=%.2fs", self._path, self._poll_interval
        )

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._thread = None
        logger.info("[AME Config] watcher stopped")

    def _loop(self) -> None:
        while not self._stop_event.wait(self._poll_interval):
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001 — the loop must survive
                logger.error("[AME Config] poll loop error: %s", exc)

    # ── polling / apply ───────────────────────────────────────────────────

    def poll_once(self) -> dict | None:
        """One poll: hash-gate, classify, apply. Returns an apply result or None."""
        with self._lock:
            self._polls += 1
        try:
            data = self._path.read_bytes()
        except OSError as exc:
            if not self._missing_warned:
                self._missing_warned = True
                logger.warning(
                    "[AME Config] watched file unreadable (%s): %s — last-good keeps running",
                    self._path, exc,
                )
            return None
        self._missing_warned = False
        digest = hashlib.sha256(data).hexdigest()
        with self._lock:
            if digest == self._last_seen_hash:
                return None  # unchanged content — strict no-op, no journal spam
            first_seen = self._last_seen_hash is None
            self._last_seen_hash = digest
            boot_echo = (
                first_seen
                and self._boot_hash is not None
                and digest == self._boot_hash
            )
        if boot_echo:
            # The exact content boot applied — observe only, keep last-good.
            with self._lock:
                self._last_good_hash = digest
            return None
        try:
            doc = load_watched_doc(self._path)
        except (OSError, yaml.YAMLError, aslots.SlotConfigError) as exc:
            return self._reject(exc)

        started = time.monotonic()
        try:
            result = self._table.apply_config(doc)
        except aslots.SlotConfigError as exc:
            return self._reject(exc)
        latency_ms = (time.monotonic() - started) * 1000.0
        with self._lock:
            self._last_apply_latency_ms = round(latency_ms, 2)
        if result.get("noop"):
            self._journal.record(
                "noop",
                f"identity-equal drop (hash {digest[:12]}) — slot state preserved",
            )
            return {"noop": True}
        with self._lock:
            self._applies += 1
            self._last_good_hash = digest
            self._last_error = None
        self._journal.record(
            "applied",
            f"slots={result.get('slots')} added={result.get('added')} "
            f"removed={result.get('removed')} changed={result.get('changed')} "
            f"latency_ms={self._last_apply_latency_ms}",
        )
        return result

    def reapply(self) -> dict | None:
        """Force one synchronous poll (operator/test re-apply path)."""
        return self.poll_once()

    def _reject(self, exc: Exception) -> dict:
        """LOUD reject: last-good config keeps running untouched (REQ AME-3)."""
        with self._lock:
            self._rejections += 1
            self._last_error = f"{type(exc).__name__}: {exc}"
        kind = (
            "rejected_never_apply"
            if isinstance(exc, aslots.NeverApplyReject)
            else "rejected_invalid"
        )
        self._journal.record(kind, self._last_error or str(exc))
        logger.error(
            "[AME Config] %s — keeping last-good config (hash %s): %s",
            kind, (self._last_good_hash or "none")[:12], exc,
        )
        return {"rejected": True, "kind": kind, "error": self._last_error}

    # ── status ────────────────────────────────────────────────────────────

    def stats(self) -> dict:
        with self._lock:
            return {
                "watched_config": str(self._path),
                "poll_interval": self._poll_interval,
                "polls": self._polls,
                "applies": self._applies,
                "rejections": self._rejections,
                "last_apply_latency_ms": self._last_apply_latency_ms,
                "last_good_hash": self._last_good_hash,
                "last_error": self._last_error,
                "journal": self._journal.snapshot(),
            }
