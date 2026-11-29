"""Session-ownership lock — the machine-checked RULE #1 invariant.

Owner 2026-11-17 15:36Z RULE #1: ONE cTrader connection on the ENTIRE
SERVER. cTrader allows one session per (app_id, account_id); a second login
silently kills the first (audit §4-7 — the ALREADY_LOGGED_IN exit-3 restart
loop class). The broker is the sole session owner; this advisory ``flock``
on ``data/ctrader-broker.pid`` makes any SECOND would-be owner fail loudly
instead of racing for the socket.

The lock is held for the broker's entire process lifetime on an open fd —
the kernel releases it on process death, so a crashed broker never leaves a
stale block (only a stale pid *file*, which ``acquire`` reclaims safely).
"""

from __future__ import annotations

import fcntl
import logging
import os
from pathlib import Path

from ctrader_broker.errors import BrokerOwnershipError

logger = logging.getLogger("ayumi.broker.ownership")


class SessionOwnership:
    """Exclusive whole-process lock over the server's cTrader session."""

    def __init__(self, lock_path: str | Path) -> None:
        self._path = Path(lock_path)
        self._fd: int | None = None

    @property
    def path(self) -> Path:
        return self._path

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        """Take the exclusive lock; raise loudly if another owner holds it.

        Raises:
            BrokerOwnershipError: the lock is held by a live process (AC-2:
                second outbound-owner attempt fails loud, no fallback).
        """
        if self._fd is not None:
            raise BrokerOwnershipError(
                "SessionOwnership.acquire called twice in-process — broker "
                "already owns the cTrader session"
            )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self._path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            holder_pid = self._read_pid()
            raise BrokerOwnershipError(
                "cTrader session ownership REFUSED: another owner holds "
                f"{self._path} (holder pid={holder_pid}). RULE #1: the broker "
                "is the ONLY session owner on this server — a second outbound "
                "session must not be started (audit §4-7)."
            ) from exc
        # Live lock taken — record our pid for diagnostics (flock itself is
        # the authority; the file content is advisory only).
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
        self._fd = fd
        logger.info("Session ownership acquired: %s (pid=%d)", self._path, os.getpid())

    def release(self) -> None:
        """Release the lock (idempotent)."""
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None
            logger.info("Session ownership released: %s", self._path)

    def describe(self) -> dict:
        """Ownership status for the health endpoint."""
        return {
            "held": self.held,
            "path": str(self._path),
            "pid": os.getpid() if self._fd is not None else self._read_pid(),
        }

    # ── Internal ───────────────────────────────────────────────────────────

    def _read_pid(self) -> int | None:
        try:
            raw = self._path.read_text().strip()
            return int(raw) if raw else None
        except (OSError, ValueError):
            return None
