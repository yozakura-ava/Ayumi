"""types.py — Shared value types for the Cabal go-live gate.

Implements the data contracts of golden spec v1.1.0 §3 (GATE-1, GATE-2, GATE-5,
GATE-10) and §4 (NFR-1, NFR-3) for slice S1.

Two invariants are load-bearing and encoded structurally rather than by
convention:

1. **Fail-closed metrics (GATE-1).** A metric value and its computability are
   separate facts. ``Metric(value=0.0, status=OK)`` is a *genuine* zero;
   ``Metric(value=None, status=EMPTY_WINDOW)`` is *not computable*. Collapsing
   these into a bare ``float | None`` is exactly the defect §8 calls out
   ("alive-but-zero stats"), so the two can never be confused by a caller.
2. **Placeholders are ``None``, never a guessed number (NFR-3).** Owner's three
   open items (A4 disposition, the heartbeat bound, grandfathering ratification)
   are ``None``/``False`` in the default contract. Consumers of those fields
   fail closed rather than substituting a plausible constant.

Nothing in this module performs I/O. Every type is a frozen dataclass so gate
decisions are hashable, comparable, and safe to replay from an audit record
(spec S4 / NFR-4).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class MetricStatus(StrEnum):
    """Computability of a single evidence metric (GATE-1 fail-closed states)."""

    OK = "ok"
    ABSENT = "absent"
    UNCOMPUTABLE = "uncomputable"
    EMPTY_WINDOW = "empty_window"


class DrawdownUnit(StrEnum):
    """The single unit semantic a drawdown number is expressed in (GATE-1/M1).

    Slice S1 silently switched units inside :func:`compute_max_drawdown`:
    fraction-of-peak when the equity peak went above zero, absolute currency
    when it never did, with both results compared against the *same*
    ``bar.max_drawdown``. That is unit-unsound — 0.0377 and 30.0 are not
    commensurable numbers.

    The unit is therefore a property of the **bar**, named and ratifiable, and
    evidence compiled under a different unit cannot clear it
    (``drawdown-unit-mismatch``). There is no fallback branch: a number is only
    ever produced in the unit the bar names, or not produced at all.

    ``ABSOLUTE_CURRENCY`` is a Owner ratification item — it is legal here, but
    only because a bar version that names it was explicitly derived and
    ratified in that unit. Nothing selects it for him.
    """

    FRACTION_OF_PEAK = "fraction-of-peak"
    ABSOLUTE_CURRENCY = "absolute-currency"


class BlockReason(StrEnum):
    """Reasons the gate refuses to produce a pass (spec §3, §8)."""

    EVIDENCE_INCOMPLETE = "evidence-incomplete"
    BAR_UNRATIFIED = "bar-unratified"
    BAR_INCOMPLETE = "bar-incomplete"
    BAR_EXPIRED = "bar-expired"
    EVIDENCE_STALE = "evidence-stale"
    BELOW_BAR = "below-bar"
    # -- Slice S2 reasons --------------------------------------------------
    #: GATE-3: the heartbeat source does not exist (no file, no health record).
    #: Distinct from ``EVIDENCE_STALE`` so "absent" can never be reported as
    #: "stale", and both are distinct from undefined.
    HEARTBEAT_ABSENT = "heartbeat-absent"
    #: GATE-1/M1: evidence was compiled in a different drawdown unit than the
    #: bar names. The two numbers are not commensurable.
    DRAWDOWN_UNIT_MISMATCH = "drawdown-unit-mismatch"
    #: GATE-6/NFR-4: the durable audit store is absent, truncated, or corrupt.
    AUDIT_STORE_UNAVAILABLE = "audit-store-unavailable"
    #: GATE-6: the ops backup is not current for today — never synced, stale by
    #: a day or more, or carrying a marker that cannot be read. "Daily" in the
    #: spec has to mean daily in the record, not "at some point recently".
    AUDIT_BACKUP_STALE = "audit-backup-stale"
    #: GATE-8: a bar derived from degraded-engine data must be re-derived once
    #: the proxy fix lands (card 91743dc1), before it may keep governing.
    RE_DERIVATION_REQUIRED = "re-derivation-required"
    # -- Slice S3 reasons (GATE-4) ------------------------------------------
    #: GATE-4/NFR-3: the demo sufficiency floor itself is unbound in the bar's
    #: temporal contract (min fills / min duration / max slippage / demo
    #: evidence max age). Owner has not named the numbers yet, so the demo stage
    #: refuses rather than guessing a plausible constant. Distinct from
    #: ``BAR_INCOMPLETE`` because that one is about the *paper* bar's own
    #: fields: a perfectly bound paper bar still cannot advance a case whose
    #: demo floor has no numbers in it.
    DEMO_FLOOR_UNBOUND = "demo-floor-unbound"
    #: No demo evidence has been joined back into the case yet. A nomination on
    #: its own is not evidence — it is a *proposal* to run the demo stage.
    DEMO_EVIDENCE_MISSING = "demo-evidence-missing"
    #: Demo evidence exists but a metric is not computable (GATE-1's
    #: alive-but-zero distinction, applied to the demo stage).
    DEMO_EVIDENCE_INCOMPLETE = "demo-evidence-incomplete"
    #: The joined demo window is older than the bar's ``demo_evidence_max_age``:
    #: measured once, still true, no longer current.
    DEMO_EVIDENCE_EXPIRED = "demo-evidence-expired"
    #: The demo window completed with zero fills. Named separately from
    #: ``DEMO_BELOW_FLOOR`` because "we ran it and nothing filled" is a
    #: different operational fact from "we ran it and not enough filled", and a
    #: reader deciding whether to retry wants them told apart.
    DEMO_ZERO_FILL = "demo-zero-fill"
    #: Genuinely short on at least one floor axis (fills, duration, slippage).
    #: The detail names which axis and by how much.
    DEMO_BELOW_FLOOR = "demo-below-floor"
    # -- Slice S4 reasons (GATE-5, GATE-9) ----------------------------------
    #: GATE-5/NFR-3: the bar's ``sign_off_ttl_seconds`` is unbound. Owner has not
    #: named the TTL, and a sign-off whose lifetime cannot be computed is not a
    #: time-boxed sign-off — it is an open-ended licence to trade real money.
    #: Distinct from ``BAR_INCOMPLETE``: a fully bound paper bar can still carry
    #: an unnamed sign-off TTL, and this is the stage that consumes it.
    SIGN_OFF_TTL_UNBOUND = "sign-off-ttl-unbound"
    #: GATE-5: no sign-off entry for this signal exists in the audit record.
    SIGN_OFF_NOT_RECORDED = "sign-off-not-recorded"
    #: GATE-5: a sign-off was recorded, but it is past its TTL as of ``now``.
    #: This is the refusal that makes "an expired sign-off cannot reach the live
    #: state" a state-machine property rather than a time-of-check observation.
    SIGN_OFF_EXPIRED = "sign-off-expired"
    #: GATE-5: a step was attempted out of order (Owner signing off a case Ava has
    #: not put forward, arming without a recorded sign-off). The ladder is
    #: ordered, and "nothing auto-advances" means the order is enforced.
    SIGN_OFF_OUT_OF_ORDER = "sign-off-out-of-order"
    #: GATE-9/NFR-3: the bar names no re-evaluation cadence. There is no default
    #: ticking: a cadence nobody ratified is not a slow cadence, it is an
    #: undefined one, and the fail-closed reading is to not re-evaluate at all.
    CADENCE_UNBOUND = "cadence-unbound"
    #: GATE-9: a re-evaluation was requested for a signal that is not live.
    LIVE_SIGNAL_NOT_ARMED = "live-signal-not-armed"


class Outcome(StrEnum):
    """Terminal disposition of one evaluation.

    Only ``PASS`` and ``NOMINATE_DEMO`` are non-blocking. Slice S1 emits
    recommendations as dry-run output; no live arming path is reachable here
    (GATE-10's consumer contract exists but is only reachable by an explicit
    caller holding a valid gate record).
    """

    PASS = "pass"  # noqa: S105 - decision enum member, not a credential
    NOMINATE_DEMO = "nominate-demo"
    BLOCK = "block"


class BarStatus(StrEnum):
    """Lifecycle of one bar version (GATE-2 atomic swap)."""

    PENDING = "pending"
    ACTIVE = "active"
    RETIRED = "retired"


class Authorization(StrEnum):
    """Authorization kind carried by an outbox record (GATE-7 side effects)."""

    DEMO_NOMINATION = "demo-nomination"
    ARMING_AUTHORIZATION = "arming-authorization"


# ---------------------------------------------------------------------------
# Signal identity
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SignalRef:
    """A *signal* is the triple (token, strategy, direction) — spec §3 GATE-1."""

    token: str
    strategy: str
    direction: str

    def __str__(self) -> str:  # pragma: no cover - display only
        return f"{self.token}/{self.strategy}/{self.direction}"


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EvidenceWindow:
    """A closed, half-open-dated evaluation window ``[start, end)``.

    The GATE-1 holdout rule is expressed here: a bar derived on window ``W`` is
    evaluated on ``W+1`` onward, so the two windows must not overlap.
    """

    label: str
    start: datetime
    end: datetime

    def overlaps(self, other: EvidenceWindow) -> bool:
        """True when this window shares any instant with ``other``."""
        return self.start < other.end and other.start < self.end

    @property
    def is_empty(self) -> bool:
        """True when the window has no positive duration."""
        return self.end <= self.start

    @property
    def duration(self) -> timedelta:
        return self.end - self.start

    def age_at(self, now: datetime) -> timedelta:
        """How long ago this window's *end* was, for staleness checks."""
        return now - self.end

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment < self.end


@dataclass(frozen=True)
class WindowPair:
    """The two windows a case must disclose: evaluation and derivation (GATE-1).

    Bundled into one case field so the holdout verdict travels with the window
    labels it describes rather than floating beside them as a bare boolean
    (slice S1/M2). ``disjoint`` is computed here, not asserted by the caller.
    """

    evaluated: EvidenceWindow
    derived: EvidenceWindow

    @property
    def disjoint(self) -> bool:
        return not self.evaluated.overlaps(self.derived)

    def render(self) -> str:
        verdict = "disjoint" if self.disjoint else "OVERLAP (holdout violated)"
        return (
            f"{self.evaluated.label} [{self.evaluated.start.date()}..{self.evaluated.end.date()}) "
            f"vs derived {self.derived.label} "
            f"[{self.derived.start.date()}..{self.derived.end.date()}) — {verdict}"
        )


# ---------------------------------------------------------------------------
# GATE-1 — evidence primitives
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Metric:
    """One evidence metric with an explicit computability status (GATE-1).

    ``value`` is only meaningful when ``status is MetricStatus.OK``. A genuine
    ``0.0`` is ``Metric(0.0, OK)``; an uncomputable metric is
    ``Metric(None, UNCOMPUTABLE)`` and yields ``evidence-incomplete``.
    """

    name: str
    value: float | None
    status: MetricStatus

    @classmethod
    def ok(cls, name: str, value: float) -> Metric:
        return cls(name=name, value=value, status=MetricStatus.OK)

    @classmethod
    def absent(cls, name: str) -> Metric:
        return cls(name=name, value=None, status=MetricStatus.ABSENT)

    @classmethod
    def uncomputable(cls, name: str) -> Metric:
        return cls(name=name, value=None, status=MetricStatus.UNCOMPUTABLE)

    @classmethod
    def empty_window(cls, name: str) -> Metric:
        return cls(name=name, value=None, status=MetricStatus.EMPTY_WINDOW)

    @property
    def is_complete(self) -> bool:
        return self.status is MetricStatus.OK

    def __str__(self) -> str:
        if self.is_complete:
            return f"{self.name}={self.value}"
        return f"{self.name}=<{self.status.value}>"


@dataclass(frozen=True)
class Trade:
    """A single closed paper trade, the raw unit the evidence compiler reads.

    This is a plain value object rather than a ledger reader: GATE-1's
    contract is over an in-memory, read-only projection of the paper ledger,
    and NFR-2 (read-only over evidence) is asserted by proving the gate never
    opens the ledger for writing (slice S2 owns the actual reader).
    """

    signal: SignalRef
    closed_at: datetime
    is_win: bool
    net_pnl: float
    confidence: float


@dataclass(frozen=True)
class SignalStats:
    """Stats block published by the evidence pipeline for one signal.

    Every field is optional on purpose. A pipeline that is *alive but useless*
    publishes a block whose values are ``None`` (or the whole block is absent);
    that is the hostile fixture §8 requires to BLOCK.
    """

    signal: SignalRef
    fp_baseline: float | None
    confidence_threshold: float | None
    calibrated_win_rate: float | None
    max_drawdown: float | None
    heartbeat_age_seconds: float | None
    heartbeat_source_present: bool


@dataclass(frozen=True)
class EvidenceSet:
    """The compiled, read-only evidence for one signal over one window.

    Produced by :mod:`cabal_gate.evidence`. ``candidates_considered`` is the
    best-of-N multiplicity (GATE-1): when a signal was *selected* as the best
    of N candidates, the stricter multiple-comparison bar applies and N is
    recorded here for the case artifact.
    """

    signal: SignalRef
    window: EvidenceWindow
    trade_count: Metric
    win_rate: Metric
    max_drawdown: Metric
    candidates_considered: int = 1
    #: The unit ``max_drawdown`` was actually compiled in (M1). It is recorded
    #: here so the bar evaluator can refuse to compare it against a bar that
    #: names a different unit — rather than both sides quietly assuming.
    drawdown_unit: DrawdownUnit = DrawdownUnit.FRACTION_OF_PEAK

    @property
    def metrics(self) -> tuple[Metric, ...]:
        return (self.trade_count, self.win_rate, self.max_drawdown)

    @property
    def is_complete(self) -> bool:
        """True only when every metric is genuinely computable."""
        return all(m.is_complete for m in self.metrics)

    @property
    def incomplete_metrics(self) -> tuple[Metric, ...]:
        return tuple(m for m in self.metrics if not m.is_complete)


# ---------------------------------------------------------------------------
# GATE-2 — ratified bar + temporal contract
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TemporalContract:
    """Validity windows governing a bar version (GATE-2, NFR-3, GATE-4).

    Owner's unresolved items are modelled as unbound placeholders, never as
    guessed constants:

    * ``heartbeat_bound_seconds`` — NFR-3 requires a *named number*; Owner has
      not named it yet (spec §11 item 2).
    * ``demo_evidence_max_age_seconds`` / ``demo_floor_*`` — GATE-4's demo
      sufficiency floor (slice S3 consumes these).
    * ``sign_off_ttl_seconds`` — Owner's TTL (slice S4 consumes this).
    * ``re_evaluation_cadence_seconds`` — GATE-9's cadence (slice S4 consumes
      this). Like every other field here it is a named number or it is nothing;
      there is no default tick.
    * ``grandfathering_ratified`` — spec §11 item 3; while False, an atomic swap
      is refused outright.

    An unbound field makes the checks that depend on it fail closed.
    """

    evidence_window_max_age_seconds: int | None = None
    demo_evidence_max_age_seconds: int | None = None
    sign_off_ttl_seconds: int | None = None
    bar_expiry_seconds: int | None = None
    heartbeat_bound_seconds: int | None = None
    demo_floor_min_fills: int | None = None
    demo_floor_min_duration_seconds: int | None = None
    demo_floor_max_slippage: float | None = None
    #: GATE-9: how often a live signal is re-evaluated against current evidence.
    #: Unbound by default; slice S4 refuses to run the cadence engine without it.
    #: Deliberately **not** part of :meth:`unbound_fields` — that method governs
    #: the paper-bar completeness check, and the cadence is consumed only by the
    #: post-arming stage (same reasoning as the S3 ``demo_floor_*`` fields).
    re_evaluation_cadence_seconds: int | None = None
    grandfathering_ratified: bool = False

    def unbound_fields(self) -> tuple[str, ...]:
        """Names of placeholder fields, for the ``bar-incomplete`` BLOCK."""
        unbound = []
        for name in (
            "evidence_window_max_age_seconds",
            "bar_expiry_seconds",
            "heartbeat_bound_seconds",
        ):
            if getattr(self, name) is None:
                unbound.append(name)
        if not self.grandfathering_ratified:
            unbound.append("grandfathering_ratified")
        return tuple(unbound)


@dataclass(frozen=True)
class BarVersion:
    """One immutable, versioned bar with its derivation provenance (GATE-2).

    ``derived_from`` and ``derived_window`` record how the thresholds were
    obtained; ``ratified_by``/``ratified_at`` record Owner's sign-off. A version
    with ``ratified_by is None`` is PENDING and can never pass anything.
    """

    version: str
    min_trade_count: int
    min_win_rate: float
    max_drawdown: float
    derived_from: str
    derived_window: EvidenceWindow
    created_at: datetime
    temporal: TemporalContract
    # Multiplicity: the exponent applied to ``min_win_rate`` for a best-of-N
    # selection. 1.0 is the identity (a single candidate). Kept in the bar (not
    # in code) so Owner can ratify the exact correction rule per version.
    best_of_n_power: float = 1.0
    status: BarStatus = BarStatus.PENDING
    ratified_by: str | None = None
    ratified_at: datetime | None = None
    # -- M1: the unit semantic of ``max_drawdown`` for THIS version ---------
    # One unit per bar, named and ratifiable. Never selected by a fallback
    # branch in the evidence compiler.
    drawdown_unit: DrawdownUnit = DrawdownUnit.FRACTION_OF_PEAK
    # -- GATE-8: degraded-engine provenance ---------------------------------
    #: True when this bar's thresholds were derived from data whose extension
    #: factors were neutral, i.e. the bar was fitted on muted engine output.
    derived_from_degraded: bool = False
    #: The silent factors named at derivation time (GATE-8 requires the case to
    #: name them, not merely to flag degradation).
    degraded_factors: tuple[str, ...] = ()
    #: Owner's explicit ``degraded-ratification: true``. Grants knowingly; it
    #: is never inferred, never defaulted, and never set by the gate itself.
    degraded_ratification: bool = False
    #: Set when the proxy fix (card 91743dc1) has landed and this degraded bar
    #: must be re-derived from non-degraded data before it governs again.
    requires_rederivation: bool = False

    # -- Ratification -------------------------------------------------------

    @property
    def is_ratified(self) -> bool:
        return self.ratified_by is not None and self.ratified_at is not None

    @property
    def is_active(self) -> bool:
        return self.status is BarStatus.ACTIVE and self.is_ratified

    # -- Multiplicity-adjusted thresholds (GATE-1) --------------------------

    def required_win_rate(self, candidates_considered: int = 1) -> float:
        """Win-rate bar for a signal selected as best-of-``N``.

        A best-of-N selection inflates the observed win rate. The bar is
        tightened by a conservative multiplicative-family correction: the
        per-candidate requirement is ``min_win_rate ** (1 / N)``, so N=1 is the
        identity and larger N demands strictly more. Monotone increasing in N.

        This rule is versioned via ``best_of_n_power`` so the exact correction is
        Owner-ratifiable rather than baked into code.
        """
        n = max(1, int(candidates_considered))
        if n <= 1:
            return self.min_win_rate
        exponent = (1.0 / n) * self.best_of_n_power
        return self.min_win_rate**exponent

    def expires_at(self) -> datetime | None:
        ttl = self.temporal.bar_expiry_seconds
        if ttl is None or self.ratified_at is None:
            return None
        return self.ratified_at + timedelta(seconds=ttl)

    def __str__(self) -> str:  # pragma: no cover - display only
        return f"{self.version}[{self.status.value}]"


# ---------------------------------------------------------------------------
# GATE-10 — gate record + consumer contract
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GateRecord:
    """An authorization record for the execution modules to consume (GATE-10).

    The arming path must refuse to arm without a valid, unexpired record of the
    right authorization kind. ``ratified`` is False for records that exist but
    were never signed off by Owner (GATE-5), which is also a refusal.
    """

    record_id: str
    signal: SignalRef
    bar_version: str
    authorization: Authorization
    issued_at: datetime
    expires_at: datetime
    ratified: bool = True
    consumed: bool = False

    def is_expired_at(self, now: datetime) -> bool:
        return now >= self.expires_at

    def age_at(self, now: datetime) -> timedelta:
        return now - self.issued_at


@dataclass(frozen=True)
class AuthorizationDecision:
    """Outcome of a GATE-10 consumer check: allow or refuse, always with a reason."""

    allowed: bool
    reason: str
    record_id: str | None = None


@dataclass(frozen=True)
class ConsumedRecord:
    """One outbox record plus its consumption result (GATE-7/GATE-10 idempotency)."""

    record: GateRecord
    decision: AuthorizationDecision
    replayed: bool = False


# ---------------------------------------------------------------------------
# Decisions + GATE-5 case artifact
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GateDecision:
    """The gate's verdict for one signal, plus the dry-run recommendation text.

    Slice S1 is a **dry-run evaluator**: ``recommendation`` is advisory output
    only. There is no code path here that arms anything.
    """

    signal: SignalRef
    outcome: Outcome
    reason: BlockReason | None
    detail: str
    bar_version: str | None = None
    recommendation: str = ""

    @property
    def blocked(self) -> bool:
        return self.outcome is Outcome.BLOCK


@dataclass(frozen=True)
class GateCase:
    """One-screen go-live case (GATE-5) — the artifact NFR-1 bounds.

    Exactly 20 fields within the 25-line budget. Two shape decisions from slice
    S2's review carry-forwards:

    * **M2 — all three bar thresholds are visible.** Slice S1 showed
      ``bar_min_win_rate``/``bar_required_win_rate`` but hid ``min_trade_count``
      and ``max_drawdown``, so two thirds of the evidence-vs-bar comparison was
      invisible on the artifact a human decides from. The two win-rate fields
      collapse to the one that actually governs (``bar_required_win_rate``,
      already multiplicity-adjusted), freeing room for the full threshold set
      plus the drawdown unit. The budget is unchanged at 20.
    * **Windows travel together.** ``evidence_window``/``derived_window``/
      ``holdout_disjoint`` collapse into one :class:`WindowPair`, because the
      disjointness verdict is meaningless without the two labels it compares.
    * **Degradation names its factors.** ``degraded_factors`` replaces the bare
      ``degraded_engine`` boolean: ``None`` means the engine is healthy, and a
      non-empty tuple means degraded *and* says which factors are silent
      (GATE-8).
    """

    signal: SignalRef
    outcome: Outcome
    reason: BlockReason | None
    trade_count: Metric
    win_rate: Metric
    max_drawdown: Metric
    bar_version: str
    bar_min_trade_count: int
    bar_required_win_rate: float
    bar_max_drawdown: float
    bar_drawdown_unit: DrawdownUnit
    best_of_n: int
    windows: WindowPair
    evidence_age_seconds: float | None
    bar_expires_in_seconds: float | None
    heartbeat_age_seconds: float | None
    degraded_factors: tuple[str, ...] | None
    concurrency_disclosure: str
    recommendation: str
    assessed_at: datetime

    def render(self) -> str:
        """Render the case as the one-screen artifact Owner and Ava read."""
        block = self.reason.value if self.reason else "none"
        lines = [
            "== CABAL GO-LIVE CASE (dry-run) ==",
            f"signal            : {self.signal}",
            f"decision          : {self.outcome.value} ({block})",
            f"evidence          : trades={self.trade_count} "
            f"win_rate={self.win_rate} max_dd={self.max_drawdown}",
            f"bar thresholds    : trades>={self.bar_min_trade_count} "
            f"win_rate>={self.bar_required_win_rate:.4f} "
            f"max_dd<={self.bar_max_drawdown:.4f} ({self.bar_drawdown_unit.value})",
            f"bar version       : {self.bar_version} (best-of-{self.best_of_n})",
            f"windows           : {self.windows.render()}",
            f"evidence age (s)  : {_fmt(self.evidence_age_seconds)}",
            f"bar expires in (s): {_fmt(self.bar_expires_in_seconds)}",
            f"heartbeat age (s) : {_fmt(self.heartbeat_age_seconds)}",
            f"degraded factors  : {_fmt_factors(self.degraded_factors)}",
            f"concurrency       : {self.concurrency_disclosure}",
            f"recommendation    : {self.recommendation}",
            f"assessed at       : {self.assessed_at.isoformat()}",
        ]
        return "\n".join(lines)

    @property
    def rendered_line_count(self) -> int:
        return len(self.render().splitlines())

    @property
    def field_count(self) -> int:
        return sum(1 for f in _dataclass_field_names(self) if not f.startswith("_"))


#: Field names GATE-5 requires on every case (NFR-1 asserts all are present).
REQUIRED_CASE_FIELDS: tuple[str, ...] = (
    "signal",
    "outcome",
    "reason",
    "trade_count",
    "win_rate",
    "max_drawdown",
    "bar_version",
    "bar_min_trade_count",
    "bar_required_win_rate",
    "bar_max_drawdown",
    "bar_drawdown_unit",
    "best_of_n",
    "windows",
    "evidence_age_seconds",
    "bar_expires_in_seconds",
    "heartbeat_age_seconds",
    "degraded_factors",
    "concurrency_disclosure",
    "recommendation",
    "assessed_at",
)


def _fmt(value: float | None) -> str:
    """Render an optional seconds value, keeping placeholders visibly unbound."""
    return "unbound" if value is None else f"{value:.0f}"


def _fmt_factors(factors: tuple[str, ...] | None) -> str:
    """Render GATE-8 degradation state, always naming the silent factors."""
    if factors is None:
        return "none (engine healthy)"
    if not factors:
        return "degraded with NO factors named (contract violation)"
    return ", ".join(factors)


def _dataclass_field_names(obj: object) -> tuple[str, ...]:
    from dataclasses import fields as _fields

    return tuple(f.name for f in _fields(obj))  # type: ignore[arg-type]
