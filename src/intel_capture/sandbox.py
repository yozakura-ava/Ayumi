"""Reader-sandbox write path — REQ ayumi-intel-1 allowlist item (S1-A2 scope).

The positive allowlist for the isolated reader is: read, sandbox
file-write, vision — nothing else. This module implements the file-write
half, workspace-scoped:

- **Context fence**: only the reader bot context (``"reader-bot"``) may
  construct a writable sandbox. Gateway/agent/orchestrator contexts are
  refused at construction (SandboxContextError) — the raw store is only
  writable through the reader context via this path.
- **Path fence**: every write resolves under the sandbox root (default
  ``data/intel_capture/sandbox`` in the workspace). Absolute paths,
  ``..`` components, and any path whose components (including symlinks)
  resolve outside the root are rejected with SandboxPathError BEFORE any
  byte is written.
- **Atomic writes**: temp file + ``os.replace`` — a failed write never
  leaves a partial captured file.

Security posture: content written through the sandbox is DATA only.
Nothing here inspects, follows, or executes written content; logs carry
sandbox-relative paths and byte counts only.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from intel_capture.capture_store import RawCaptureStore

logger = logging.getLogger("ayumi.intel.sandbox")

#: The only context allowed to write the raw store via the sandbox path.
READER_CONTEXT = "reader-bot"

ALLOWED_WRITE_CONTEXTS = frozenset({READER_CONTEXT})

#: Workspace-scoped default root (relative to the workspace cwd).
DEFAULT_SANDBOX_ROOT = "data/intel_capture/sandbox"


class SandboxError(Exception):
    """Base class for reader-sandbox failures."""


class SandboxContextError(SandboxError):
    """A non-reader context attempted to open a writable sandbox."""


class SandboxPathError(SandboxError):
    """A write path escaped the sandbox root (traversal/symlink/absolute)."""


class ReaderSandbox:
    """Workspace-scoped write sandbox restricted to the reader-bot context."""

    def __init__(
        self,
        root: str | Path = DEFAULT_SANDBOX_ROOT,
        *,
        context: str = READER_CONTEXT,
    ) -> None:
        if context not in ALLOWED_WRITE_CONTEXTS:
            raise SandboxContextError(
                f"context {context!r} may not write via the sandbox path; "
                f"only {READER_CONTEXT!r} is allowed (REQ ayumi-intel-1)"
            )
        self.context = context
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    # ── path fence ────────────────────────────────────────────────────────

    def resolve(self, rel_path: str | Path) -> Path:
        """Resolve ``rel_path`` inside the sandbox or raise SandboxPathError.

        Rejects absolute paths, ``..`` traversal components, and any path
        (including symlinked components) that resolves outside the root.
        """
        candidate = Path(rel_path)
        if candidate.is_absolute():
            raise SandboxPathError(
                f"absolute paths are outside the sandbox: {str(rel_path)!r}"
            )
        if any(part == ".." for part in candidate.parts):
            raise SandboxPathError(f"path traversal ('..') rejected: {str(rel_path)!r}")
        if not candidate.parts or str(candidate) in (".", ""):
            raise SandboxPathError("empty sandbox-relative path")
        resolved = (self.root / candidate).resolve()
        if resolved != self.root and self.root not in resolved.parents:
            raise SandboxPathError(
                f"resolved path escapes the sandbox root: {str(rel_path)!r}"
            )
        return resolved

    # ── write path ────────────────────────────────────────────────────────

    def write_bytes(self, rel_path: str | Path, data: bytes) -> Path:
        """Atomically write bytes inside the sandbox; returns the stored path."""
        resolved = self.resolve(rel_path)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=resolved.parent, prefix=f".{resolved.name}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp_path, resolved)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        logger.info(
            "sandbox write: bytes=%d path=%s (context=%s)",
            len(data), rel_path, self.context,
        )
        return resolved

    def write_text(
        self, rel_path: str | Path, text: str, *, encoding: str = "utf-8"
    ) -> Path:
        return self.write_bytes(rel_path, text.encode(encoding))

    # ── raw store seam ────────────────────────────────────────────────────

    def open_store(
        self, db_relpath: str | Path = "raw_capture.duckdb", **store_kwargs: Any
    ) -> RawCaptureStore:
        """Open the quarantine raw store strictly inside the sandbox root.

        This is the only sanctioned way for the reader context to obtain a
        writable RawCaptureStore: the DB file must live under the sandbox
        (workspace-scoped data/ path).
        """
        resolved = self.resolve(db_relpath)
        return RawCaptureStore(resolved, **store_kwargs)
