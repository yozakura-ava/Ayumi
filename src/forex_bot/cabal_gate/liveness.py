"""liveness.py — GATE-3 liveness and validity input.

GATE-3 states it in two sentences and both are load-bearing:

* "case includes heartbeat age. Stale heartbeat → BLOCK ``stale-evidence``."
* "**Absent heartbeat source** (no file, no health record) → BLOCK, never
  undefined."

The second sentence is the one that fails silently in practice. A missing
heartbeat is not a heartbeat that happens to be young, and it is emphatically
not a check that returns ``None`` and gets skipped by some later caller. It is
a distinct, named outcome (:attr:`BlockReason.HEARTBEAT_ABSENT`) so that
"absent" can never be reported as "stale", and neither can be reported as
"fine" by a downstream ``if age is not None``.

**Read-only over the source.** Per spec §6 the heartbeat source is owned by
Tomoe's cron lane; this module only *reads* it. It never writes a ledger, never
touches cron state, and never repairs a missing source — a dead pipeline is a
condition to record, not a fault to paper over.

**The bound is a named number, not a constant (NFR-3).** The staleness bound
comes from ``bar.temporal.heartbeat_bound_seconds``. An unbound bound is
itself a fail-closed BLOCK, because "we could not check liveness" must not
read as "liveness is fine".
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from .types import BlockReason, GateDecision, Outcome, SignalRef


class HeartbeatSource(StrEnum):
    """Where a heartbeat reading came from (spec §6 — all owners are external)."""

    #: mtime of the paper ledger directory/file.
    LEDGER_MTIME = "ledger-mtime"
    #: Last-success record published by the cron lane's health surface.
    CRON_HEALTH = "cron-health"
    #: No source exists at all — no file, no health record.
    ABSENT = "absent"


@dataclass(frozen=True)
class HeartbeatReading:
    """One liveness observation: where it came from, and how old it is.

    ``age_seconds is None`` is a *first-class* state, never a placeholder that
    a caller might treat as zero or as "unknown, assume fresh". Combined with
    the source it yields :attr:`is_absent`.
    """

    source: HeartbeatSource
    age_seconds: float | None
    observed_at: datetime
    detail: str

    @property
    def is_absent(self) -> bool:
        """True when no usable source produced this reading (GATE-3)."""
        return self.source is HeartbeatSource.ABSENT or self.age_seconds is None

    @property
    def is_alive(self) -> bool:
        """True when a source exists and its age is well-formed (>= 0)."""
        return not self.is_absent and self.age_seconds is not None and self.age_seconds >= 0

    def render(self) -> str:
        if self.is_absent:
            return f"absent ({self.source.value}) — {self.detail}"
        return f"{self.source.value} age={self.age_seconds:.0f}s"


def read_ledger_mtime(path: Path, *, now: datetime) -> HeartbeatReading:
    """Read the ledger's mtime as the heartbeat. READ ONLY (spec §6).

    A missing path, an unreadable one, or one stamped in the future (clock
    skew) all produce ABSENT rather than a plausible number.
    """
    try:
        mtime = path.stat().st_mtime
    except OSError as exc:
        return HeartbeatReading(
            source=HeartbeatSource.ABSENT,
            age_seconds=None,
            observed_at=now,
            detail=f"ledger heartbeat source unreadable at {path}: {exc.strerror or exc}",
        )
    age = (now.timestamp() - mtime)
    if age < 0:
        return HeartbeatReading(
            source=HeartbeatSource.ABSENT,
            age_seconds=None,
            observed_at=now,
            detail=f"ledger mtime at {path} is {abs(age):.0f}s in the future; unusable as a heartbeat",
        )
    return HeartbeatReading(
        source=HeartbeatSource.LEDGER_MTIME,
        age_seconds=age,
        observed_at=now,
        detail=f"ledger mtime at {path}",
    )


def read_cron_health(
    last_successes: Sequence[datetime],
    *,
    now: datetime,
    lane: str = "evidence-pipeline",
) -> HeartbeatReading:
    """Read the cron lane's last-success record. READ ONLY (spec §6).

    An empty sequence means the health surface published nothing — the
    "no health record" half of GATE-3's absent-source clause.
    """
    if not last_successes:
        return HeartbeatReading(
            source=HeartbeatSource.ABSENT,
            age_seconds=None,
            observed_at=now,
            detail=f"no health record for lane {lane!r}",
        )
    latest = max(last_successes)
    age = (now - latest).total_seconds()
    if age < 0:
        return HeartbeatReading(
            source=HeartbeatSource.ABSENT,
            age_seconds=None,
            observed_at=now,
            detail=f"cron health record for lane {lane!r} is in the future; unusable as a heartbeat",
        )
    return HeartbeatReading(
        source=HeartbeatSource.CRON_HEALTH,
        age_seconds=age,
        observed_at=now,
        detail=f"last success for lane {lane!r}",
    )


def evaluate_liveness(
    reading: HeartbeatReading,
    *,
    bound_seconds: int | None,
    signal: SignalRef,
) -> GateDecision | None:
    """Return a blocking decision, or ``None`` when the heartbeat is healthy.

    Check order is deliberately: **absent → unbound bound → stale**.

    * Absent beats everything. A pipeline with no heartbeat has not proved it
      is alive, so comparing its (non-existent) age to a bound is meaningless.
    * An unbound bound (NFR-3) is a fail-closed BLOCK, not a skipped check.
    * Only a source that exists and is inside the bound may proceed.
    """
    if reading.is_absent:
        return GateDecision(
            signal=signal,
            outcome=Outcome.BLOCK,
            reason=BlockReason.HEARTBEAT_ABSENT,
            detail=f"heartbeat source absent: {reading.detail}",
            recommendation="restore the evidence pipeline's liveness signal; nothing advances",
        )

    if bound_seconds is None:
        return GateDecision(
            signal=signal,
            outcome=Outcome.BLOCK,
            reason=BlockReason.BAR_INCOMPLETE,
            detail=(
                "heartbeat bound is unbound in the ratified bar (NFR-3); "
                "liveness could not be checked"
            ),
            recommendation="name the heartbeat bound in the bar before any pass",
        )

    age = reading.age_seconds
    # Narrowed explicitly rather than with `assert`: a stripped fail-closed
    # guard under -O would be worse than no guard at all.
    if age is None or age > bound_seconds:
        shown = "unreadable" if age is None else f"{age:.0f}s"
        return GateDecision(
            signal=signal,
            outcome=Outcome.BLOCK,
            reason=BlockReason.EVIDENCE_STALE,
            detail=(
                f"heartbeat age {shown} exceeds the ratified bound of {bound_seconds}s "
                f"(source {reading.source.value})"
            ),
            recommendation="pipeline is stale; nothing advances",
        )

    return None


def read_and_evaluate(
    *,
    signal: SignalRef,
    now: datetime,
    bound_seconds: int | None,
    ledger_path: Path | None = None,
    cron_last_successes: Sequence[datetime] | None = None,
) -> tuple[HeartbeatReading, GateDecision | None]:
    """Read whichever source is configured, then evaluate it.

    With no source configured at all the reading is ABSENT — the caller cannot
    accidentally get a healthy heartbeat by configuring nothing.
    """
    if ledger_path is not None:
        reading = read_ledger_mtime(ledger_path, now=now)
    elif cron_last_successes is not None:
        reading = read_cron_health(cron_last_successes, now=now)
    else:
        reading = HeartbeatReading(
            source=HeartbeatSource.ABSENT,
            age_seconds=None,
            observed_at=now,
            detail="no heartbeat source configured (neither ledger path nor cron health)",
        )
    return reading, evaluate_liveness(reading, bound_seconds=bound_seconds, signal=signal)


__all__ = [
    "HeartbeatReading",
    "HeartbeatSource",
    "evaluate_liveness",
    "read_and_evaluate",
    "read_cron_health",
    "read_ledger_mtime",
]
