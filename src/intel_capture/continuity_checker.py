"""Standalone capture-continuity checker — REQ ayumi-intel-14.

Capture-fidelity invariant: a capture row exists before analysis, and a
standalone checker proves nothing was silently hidden. This checker:

- runs OUTSIDE the gateway agent process — a plain CLI over the capture
  DuckDB (read-only attach; no gateway, agent, or adapter imports);
- checks message_id continuity per (platform, group_id): any missing
  integer id between the smallest and largest captured id is a gap;
- alarms (exit 2) on gaps, stays silent (exit 0) on clean stores, and
  reports exit 1 when the store itself cannot be read — with a bounded
  retry/backoff on the attach: DuckDB holds an EXCLUSIVE file lock for
  the lifetime of a writer connection, so while a capture-writer session
  is open a cross-process read-only attach fails (IOException:
  conflicting lock). Three short retries ride out a session that closes
  mid-tick; a still-open writer session exits 1 with JSON
  ``"reason": "lock_contention"``;
- prints machine-readable JSON on stdout in every terminal path.

Intended host scheduling: deploy/systemd/ayumi-intel-continuity-check
.timer (user-scope systemd timer). Enablement is owner-gated — see
docs/runbooks/intel-capture-continuity.md. Do not wire this into the
gateway agent process.

Output schema (stdout JSON)::

    {
      "checker": "intel_capture.continuity_checker",
      "checked_at": "2026-11-17T22:00:00+00:00",
      "db": "<path>",
      "status": "clean" | "gaps" | "error",
      "reason": "lock_contention",  # exit 1 only: writer session held the file lock
      "groups": [
        {"platform": ..., "group_id": ..., "min_message_id": ...,
         "max_message_id": ..., "message_count": ...,
         "gaps": [...], "gap_count": ...}
      ],
      "gap_count": <int total>
    }

Privacy: the checker reads key columns only (platform, group_id,
message_id). It never reads raw_text, media, or poster fields, and its
output carries ids and counts only — no member identities.

Concurrency (true DuckDB 2.0 semantics): the capture writer holds an
exclusive file lock for its connection's whole lifetime — a read-only
attach from another process FAILS while a writer session is open (the
store's fcntl single-writer lock fences writers only; it does not
shield readers). Keep capture-writer sessions short (open → insert →
close); the checker retries briefly and a ``lock_contention`` exit 1
during an open writer session is expected, not an alarm. See
docs/runbooks/intel-capture-continuity.md.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import duckdb

logger = logging.getLogger("ayumi.intel.continuity_checker")

DEFAULT_DB_PATH = "data/intel_capture/raw_capture.duckdb"

EXIT_ERROR = 1   # store unreadable / unexpected — checker could not run
EXIT_CLEAN = 0   # continuity holds — no alarm
EXIT_ALARM = 2   # sequence gap(s) detected

# Bounded retry on the read-only attach: DuckDB holds an exclusive file
# lock for the lifetime of a writer connection, so a tick landing inside
# an open capture-writer session cannot attach. Writer sessions are
# short (open -> insert -> close); a few short retries ride that out.
ATTACH_ATTEMPTS = 3
ATTACH_BACKOFF_SECONDS = 0.5


def scan_gaps(message_ids: Sequence[int]) -> list[int]:
    """Missing ids inside the [min, max] captured range, ascending.

    Unordered input is fine; an empty or single-id range has no gaps.
    """
    ids = sorted(set(int(m) for m in message_ids))
    if len(ids) < 2:
        return []
    present = set(ids)
    return [i for i in range(ids[0], ids[-1] + 1) if i not in present]


class LockContentionError(RuntimeError):
    """Read-only attach blocked: a writer session holds the DuckDB file lock."""


def is_lock_conflict(exc: Exception) -> bool:
    """True for DuckDB's cross-process writer-lock IOException."""
    text = str(exc).lower()
    return "could not set lock" in text or "conflicting lock" in text


def _attach_read_only(db_path: str | Path) -> duckdb.DuckDBPyConnection:
    """Read-only attach with bounded retry/backoff on writer lock contention.

    DuckDB holds an exclusive file lock for the lifetime of a writer
    connection: a read-only attach from another process fails with an
    IOException while a writer session is open. Capture-writer sessions
    are short (open -> insert -> close), so a few short retries normally
    ride out a tick landing mid-write; a still-open writer session
    surfaces as LockContentionError (exit 1, reason "lock_contention").
    Non-lock errors propagate unchanged.
    """
    last_exc: Exception | None = None
    for attempt in range(1, ATTACH_ATTEMPTS + 1):
        try:
            return duckdb.connect(str(db_path), read_only=True)
        except duckdb.Error as exc:
            if not is_lock_conflict(exc):
                raise
            last_exc = exc
            if attempt < ATTACH_ATTEMPTS:
                time.sleep(ATTACH_BACKOFF_SECONDS)
    raise LockContentionError(
        "capture store busy: writer session holds the DuckDB file lock "
        f"after {ATTACH_ATTEMPTS} attempts "
        f"({ATTACH_BACKOFF_SECONDS:.1f}s backoff between attempts): {last_exc}"
    ) from last_exc


def check_store(db_path: str | Path) -> dict[str, Any]:
    """Read-only continuity scan of one capture store."""
    conn = _attach_read_only(db_path)
    try:
        rows = conn.execute(
            "SELECT platform, group_id, message_id FROM raw_capture"
        ).fetchall()
    finally:
        conn.close()

    grouped: dict[tuple[str, str], set[int]] = {}
    for platform, group_id, message_id in rows:
        grouped.setdefault((str(platform), str(group_id)), set()).add(int(message_id))

    groups: list[dict[str, Any]] = []
    total_gaps = 0
    for (platform, group_id), ids in sorted(grouped.items()):
        gaps = scan_gaps(ids)
        total_gaps += len(gaps)
        groups.append(
            {
                "platform": platform,
                "group_id": group_id,
                "min_message_id": min(ids),
                "max_message_id": max(ids),
                "message_count": len(ids),
                "gaps": gaps,
                "gap_count": len(gaps),
            }
        )
    return {
        "checker": "intel_capture.continuity_checker",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "db": str(db_path),
        "status": "gaps" if total_gaps else "clean",
        "groups": groups,
        "gap_count": total_gaps,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="intel_capture.continuity_checker",
        description=(
            "Standalone capture-continuity checker (REQ ayumi-intel-14). "
            "Exit 0 clean, 2 gap alarm, 1 error. JSON on stdout."
        ),
    )
    parser.add_argument(
        "--db",
        default=DEFAULT_DB_PATH,
        help=f"capture store path (default: {DEFAULT_DB_PATH})",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        report = check_store(args.db)
    except LockContentionError as exc:
        error_report = {
            "checker": "intel_capture.continuity_checker",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "db": str(args.db),
            "status": "error",
            "reason": "lock_contention",
            "error": f"{type(exc).__name__}: {exc}",
        }
        print(json.dumps(error_report, indent=2, sort_keys=True))
        logger.error(
            "capture store busy: writer session holds the file lock db=%s", args.db
        )
        return EXIT_ERROR
    except Exception as exc:  # noqa: BLE001 — terminal machine-readable error path
        error_report = {
            "checker": "intel_capture.continuity_checker",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "db": str(args.db),
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }
        print(json.dumps(error_report, indent=2, sort_keys=True))
        logger.error("continuity check failed for db=%s (aggregate only)", args.db)
        return EXIT_ERROR

    print(json.dumps(report, indent=2, sort_keys=True))
    if report["status"] == "gaps":
        logger.warning(
            "capture continuity ALARM: %d gap(s) across %d group(s)",
            report["gap_count"], len(report["groups"]),
        )
        return EXIT_ALARM
    logger.info("capture continuity clean across %d group(s)", len(report["groups"]))
    return EXIT_CLEAN


if __name__ == "__main__":  # pragma: no cover — CLI entry
    raise SystemExit(main())
