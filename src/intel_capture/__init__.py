"""Ayumi intel quarantine capture layer (spec: docs/specs/ayumi-intel-1.1.2.md).

S1-A2 surface (card 68d3ecee):

- :class:`intel_capture.capture_store.RawCaptureStore` — quarantine raw
  capture store (REQ ayumi-intel-3, edits/tombstones per REQ-15).
- :class:`intel_capture.sandbox.ReaderSandbox` — reader-bot-only,
  workspace-scoped write path (REQ ayumi-intel-1 allowlist item).
- :mod:`intel_capture.continuity_checker` — standalone message_id
  continuity checker (REQ ayumi-intel-14); runs outside the gateway agent
  process, suitable for a systemd timer (deploy/systemd/).

Security posture: raw_text and media are DATA only — nothing in this
package follows links, executes files, or shells out on content. Log
lines carry message keys and aggregate counters only; poster identities
and message bodies are never logged.
"""

from intel_capture.capture_store import (
    CapturedMessage,
    InsertReceipt,
    RawCaptureStore,
    UnknownMessageError,
    compute_content_hash,
    hash_media_bytes,
)
from intel_capture.sandbox import (
    READER_CONTEXT,
    ReaderSandbox,
    SandboxContextError,
    SandboxError,
    SandboxPathError,
)

__all__ = [
    "CapturedMessage",
    "InsertReceipt",
    "RawCaptureStore",
    "UnknownMessageError",
    "compute_content_hash",
    "hash_media_bytes",
    "READER_CONTEXT",
    "ReaderSandbox",
    "SandboxContextError",
    "SandboxError",
    "SandboxPathError",
]
