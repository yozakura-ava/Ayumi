"""Card b761beaf AC3-3 — SignalStatsRecorder survives a broken CWD.

Incident root cause: the running process's CWD was deleted (worktree
relocation), so ``Path(log_path).resolve()`` (and getcwd) raised
FileNotFoundError [Errno 2] inside SignalStatsRecorder.__init__ /
_append_line — the recorder died instead of staying alive.

Hardening: parent-resolve/mkdir is wrapped in try/except OSError →
CRITICAL (once with the path) and the recorder stays alive; every append
retries the parent prep.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

import pytest

from signal_engine.signal_stats import SignalRecord, SignalStatsRecorder


def _record() -> SignalRecord:
    return SignalRecord(
        signal_id="",
        timestamp=datetime.now(timezone.utc).isoformat(),
        strategy="test",
        symbol="EURUSD",
        direction="long",
        confidence=0.7,
    )


def test_constructor_survives_path_resolve_oserror(
    tmp_path: Path, caplog, monkeypatch,
) -> None:
    """Patching Path.resolve to raise OSError simulates the deleted-CWD
    incident: the constructor must NOT raise and must log CRITICAL."""
    target = tmp_path / "stats" / "signal_stats.jsonl"

    def broken_resolve(self, strict=False):
        raise OSError(2, "No such file or directory (cwd deleted)")

    monkeypatch.setattr(Path, "resolve", broken_resolve)
    with caplog.at_level(logging.CRITICAL, logger="ayumi.signal_stats.recorder"):
        recorder = SignalStatsRecorder(str(target))  # must not raise
    assert any(
        "cannot prepare stats parent dir" in rec.message
        for rec in caplog.records
        if rec.levelno >= logging.CRITICAL
    ), "expected the CRITICAL broken-parent log"
    assert str(target) in " ".join(
        rec.getMessage() for rec in caplog.records
        if rec.levelno >= logging.CRITICAL
    )


def test_append_retries_and_survives_broken_cwd(
    tmp_path: Path, caplog, monkeypatch,
) -> None:
    """After a broken-cwd __init__, each append retries the parent prep,
    logs CRITICAL on failure, and the recorder stays alive (no raise)."""
    target = tmp_path / "stats" / "signal_stats.jsonl"
    # Build the recorder while the filesystem is healthy, then break cwd
    # semantics for the appends (mkdir/resolve raise via os.getcwd).
    recorder = SignalStatsRecorder(str(target))

    import os as _os

    def broken_mkdir(self, mode=0o777, parents=False, exist_ok=False):
        raise FileNotFoundError(2, "No such file or directory (cwd deleted)")

    monkeypatch.setattr(Path, "mkdir", broken_mkdir)
    with caplog.at_level(logging.CRITICAL, logger="ayumi.signal_stats.recorder"):
        # Two appends: both must retry, both must log CRITICAL, neither
        # may raise.
        recorder.record_signal(_record())
        recorder.record_signal(_record())
    criticals = [
        rec.getMessage() for rec in caplog.records
        if rec.levelno >= logging.CRITICAL and "append parent prep failed" in rec.getMessage()
    ]
    assert len(criticals) >= 2, (
        f"expected a CRITICAL retry log per append, got {criticals}"
    )


def test_recorder_recovers_when_cwd_restored(tmp_path: Path) -> None:
    """End-to-end: broken prep → later healthy append actually writes."""
    target = tmp_path / "stats" / "signal_stats.jsonl"
    recorder = SignalStatsRecorder(str(target))

    import os as _os

    def broken_mkdir(self, mode=0o777, parents=False, exist_ok=False):
        raise FileNotFoundError(2, "No such file or directory (cwd deleted)")

    broken = Path.mkdir
    Path.mkdir = broken_mkdir  # type: ignore[assignment]
    try:
        recorder.record_signal(_record())  # dropped, recorder alive
    finally:
        Path.mkdir = broken  # type: ignore[assignment]
    recorder.record_signal(_record())  # retries → succeeds
    assert target.exists(), "append must succeed once the prep stops failing"
    assert b"test" in target.read_bytes()
