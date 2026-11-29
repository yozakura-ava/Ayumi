"""bar.py — GATE-2 ratified bar, version registry, and atomic swap.

The bar is the numeric threshold set plus its **temporal contract** (spec §3
GATE-2). Three properties are enforced here and nowhere else:

1. **An unratified active version yields zero passes.** A version is only
   ``ACTIVE`` once Owner has ratified it; :meth:`BarRegistry.active_bar` and
   :meth:`BarRegistry.evaluate` refuse to pass anything against PENDING.
2. **Atomic swap.** Re-derivation creates a new PENDING version. The old version
   stays ACTIVE until the new one is ratified, and ratification swaps the two in
   a single validated operation. A failed ratification mutates nothing.
3. **Grandfathering.** A swap never auto-invalidates an already-live signal;
   live signals are re-evaluated against the new bar at the next cycle, and a
   fail emits a disarm recommendation (GATE-9, slice S4). Because Owner has not
   yet ratified the swap semantics (spec §11 item 3), ``grandfathering_ratified``
   is False by default and the swap is **refused** until he does — fail-closed
   on an unratified rule rather than guessing at it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timedelta

from .types import (
    BarStatus,
    BarVersion,
    BlockReason,
    EvidenceSet,
    GateDecision,
    Outcome,
    SignalRef,
    TemporalContract,
)

#: Card tracking the EI proxy fix. When it lands, every bar derived from
#: degraded (neutral-factor) engine data must be re-derived (GATE-8).
PROXY_FIX_CARD = "91743dc1"


class RatificationError(ValueError):
    """A ratification attempt was invalid; the registry is left untouched."""


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class BarRegistry:
    """Versioned bar store with atomic pending->active swap."""

    def __init__(self, versions: Iterable[BarVersion] | None = None) -> None:
        self._versions: dict[str, BarVersion] = {}
        for version in versions or ():
            # Constructor seeding accepts any state; :meth:`restore` enforces the
            # invariants, :meth:`add` the PENDING-only rule.
            self.restore(version)

    # -- Reads --------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._versions)

    def __contains__(self, version_id: str) -> bool:
        return version_id in self._versions

    def get(self, version_id: str) -> BarVersion:
        try:
            return self._versions[version_id]
        except KeyError:
            raise RatificationError(f"unknown bar version: {version_id}") from None

    def versions(self) -> tuple[BarVersion, ...]:
        return tuple(self._versions.values())

    def active_bar(self) -> BarVersion | None:
        """The single ACTIVE + ratified version, or None.

        More than one active version is an invariant violation, not a
        best-effort pick: the registry refuses to choose.
        """
        actives = [v for v in self._versions.values() if v.status is BarStatus.ACTIVE]
        ratified_actives = [v for v in actives if v.is_ratified]
        if len(ratified_actives) > 1:
            raise RatificationError(
                "registry invariant violated: multiple ratified ACTIVE bar versions "
                f"({', '.join(v.version for v in ratified_actives)})"
            )
        return ratified_actives[0] if ratified_actives else None

    def pending_bars(self) -> tuple[BarVersion, ...]:
        return tuple(v for v in self._versions.values() if v.status is BarStatus.PENDING)

    def retired_bars(self) -> tuple[BarVersion, ...]:
        return tuple(v for v in self._versions.values() if v.status is BarStatus.RETIRED)

    # -- Writes -------------------------------------------------------------

    def add(self, version: BarVersion) -> BarVersion:
        """Register a new PENDING version (re-derivation creates, never replaces)."""
        if version.version in self._versions:
            raise RatificationError(f"bar version already registered: {version.version}")
        if version.status is not BarStatus.PENDING:
            raise RatificationError("new versions must be registered as PENDING")
        self._versions[version.version] = version
        return version

    def restore(self, version: BarVersion) -> BarVersion:
        """Re-hydrate an already-ratified version from a durable store.

        Distinct from :meth:`add` because a replay/restart (NFR-4) legitimately
        finds versions in ACTIVE or RETIRED state. The one invariant enforced
        here is that at most one ratified ACTIVE version exists.
        """
        if version.version in self._versions:
            raise RatificationError(f"bar version already registered: {version.version}")
        if version.status is BarStatus.ACTIVE and not version.is_ratified:
            raise RatificationError(
                f"cannot restore ACTIVE bar {version.version} without a ratification record"
            )
        if version.status is BarStatus.ACTIVE:
            existing = [v for v in self._versions.values() if v.status is BarStatus.ACTIVE and v.is_ratified]
            if existing:
                raise RatificationError(
                    f"cannot restore {version.version}: {existing[0].version} is already the active bar"
                )
        self._versions[version.version] = version
        return version

    def ratify(self, version_id: str, *, ratified_by: str, ratified_at: datetime) -> BarVersion:
        """Atomically swap ``version_id`` from PENDING to ACTIVE.

        The swap is all-or-nothing. Every precondition is checked *before* any
        mutation, so a rejected ratification leaves the previously ACTIVE bar in
        place — the old bar keeps governing until a new one is genuinely
        ratified (GATE-2).

        Preconditions:
          * the version exists and is PENDING;
          * ``ratified_by`` is ``owner`` (the spec's only valid ratifier);
          * the version's temporal contract is fully bound — an unbound
            placeholder field would leave a required check undefined;
          * grandfathering semantics are ratified (spec §11 item 3).
        """
        version = self.get(version_id)

        if version.status is not BarStatus.PENDING:
            raise RatificationError(f"only PENDING versions can be ratified; {version_id} is {version.status.value}")
        if ratified_by != "owner":
            raise RatificationError(f"bar must be ratified by 'owner'; got {ratified_by!r}")
        unbound = version.temporal.unbound_fields()
        if unbound:
            raise RatificationError(
                f"bar {version_id} has unbound temporal fields ({', '.join(unbound)}); "
                "ratification would leave a required check undefined"
            )
        if not version.temporal.grandfathering_ratified:
            raise RatificationError(
                f"bar {version_id} carries unratified grandfathering semantics; "
                "a swap could silently invalidate live signals"
            )
        if version.derived_from_degraded and not version.degraded_ratification:
            # GATE-8: a bar fitted on muted extension factors may be ratified
            # only with Owner's explicit, knowing grant. The flag is never
            # inferred from the data and never defaulted by the gate.
            raise RatificationError(
                f"bar {version_id} was derived from degraded-engine data "
                f"(silent factors: {', '.join(version.degraded_factors) or 'unnamed'}) "
                "and requires an explicit degraded-ratification: true grant from owner"
            )
        if version.requires_rederivation:
            raise RatificationError(
                f"bar {version_id} was derived from degraded data and the proxy fix "
                f"({PROXY_FIX_CARD}) has landed; it must be re-derived from "
                "non-degraded data before it can be ratified"
            )

        # -- commit point: past here, the swap cannot fail --
        previous_active = self.active_bar()
        promoted = replace(version, status=BarStatus.ACTIVE, ratified_by=ratified_by, ratified_at=ratified_at)
        self._versions[version_id] = promoted
        if previous_active is not None and previous_active.version != version_id:
            # Grandfathering: the old bar is RETIRED, but nothing downstream is
            # invalidated. Live signals are re-evaluated against the new bar at
            # the next cycle (GATE-9), and only a *fail* there emits a
            # disarm recommendation, which Owner decides.
            self._versions[previous_active.version] = replace(previous_active, status=BarStatus.RETIRED)
        return promoted


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def evaluate_evidence_against_bar(
    evidence: EvidenceSet,
    bar: BarVersion | None,
    *,
    now: datetime,
) -> GateDecision:
    """Compare compiled evidence against one bar version.

    Returns a :class:`GateDecision`; only ``PASS``/``NOMINATE_DEMO`` are
    non-blocking. Checks are ordered fail-closed: ratification, then bar
    completeness, then bar expiry, then evidence completeness, then thresholds.
    """
    signal = evidence.signal

    if bar is None:
        return _block(signal, BlockReason.BAR_UNRATIFIED, "no active bar version", recommendation="hold")

    if not bar.is_ratified:
        # An unratified active version yields zero passes, without exception.
        return _block(
            signal,
            BlockReason.BAR_UNRATIFIED,
            f"bar {bar.version} is not ratified by owner",
            bar_version=bar.version,
            recommendation="hold",
        )

    unbound = bar.temporal.unbound_fields()
    if unbound:
        return _block(
            signal,
            BlockReason.BAR_INCOMPLETE,
            f"bar {bar.version} unbound fields: {', '.join(unbound)}",
            bar_version=bar.version,
            recommendation="hold",
        )

    expires_at = bar.expires_at()
    if expires_at is not None and now >= expires_at:
        return _block(
            signal,
            BlockReason.BAR_EXPIRED,
            f"bar {bar.version} expired at {expires_at.isoformat()}",
            bar_version=bar.version,
            recommendation="re-derive the bar and seek ratification",
        )

    if bar.requires_rederivation:
        # GATE-8 trigger: the proxy fix landed, so a bar fitted on muted factors
        # must not keep governing.
        return _block(
            signal,
            BlockReason.RE_DERIVATION_REQUIRED,
            f"bar {bar.version} was derived from degraded-engine data and the proxy fix "
            f"({PROXY_FIX_CARD}) has landed; re-derivation from non-degraded data is mandatory",
            bar_version=bar.version,
            recommendation=f"re-derive the bar from non-degraded data (fix card {PROXY_FIX_CARD})",
        )

    if not evidence.is_complete:
        detail = ", ".join(str(m) for m in evidence.incomplete_metrics)
        return _block(
            signal,
            BlockReason.EVIDENCE_INCOMPLETE,
            detail,
            bar_version=bar.version,
            recommendation="no measurement available; do not advance",
        )

    # M1: the two sides must agree on the unit before any number is compared.
    # Slice S1 let the compiler pick its own unit from the sign of the ledger.
    if evidence.drawdown_unit is not bar.drawdown_unit:
        return _block(
            signal,
            BlockReason.DRAWDOWN_UNIT_MISMATCH,
            f"evidence max_drawdown was compiled as {evidence.drawdown_unit.value} but "
            f"bar {bar.version} is expressed in {bar.drawdown_unit.value}; the two are "
            "not commensurable",
            bar_version=bar.version,
            recommendation="recompile the evidence in the bar's unit, or re-derive the bar in that unit",
        )

    # Staleness of the evidence window itself.
    max_age = bar.temporal.evidence_window_max_age_seconds
    if max_age is not None:
        age = evidence.window.age_at(now).total_seconds()
        if age > max_age:
            return _block(
                signal,
                BlockReason.EVIDENCE_STALE,
                f"evidence window ended {age:.0f}s ago (max {max_age}s)",
                bar_version=bar.version,
                recommendation="refresh the evidence window",
            )

    # Narrowed explicitly rather than with `assert`: an assert is stripped under
    # -O, and a stripped fail-closed guard would be worse than none at all.
    trade_count = evidence.trade_count.value
    win_rate = evidence.win_rate.value
    max_drawdown = evidence.max_drawdown.value
    if trade_count is None or win_rate is None or max_drawdown is None:
        return _block(
            signal,
            BlockReason.EVIDENCE_INCOMPLETE,
            "a metric carried OK status but no value",
            bar_version=bar.version,
            recommendation="no measurement available; do not advance",
        )

    n = evidence.candidates_considered
    required_wr = bar.required_win_rate(n)

    if trade_count < bar.min_trade_count:
        return _block(
            signal,
            BlockReason.BELOW_BAR,
            f"trade count {trade_count:.0f} < bar {bar.min_trade_count}",
            bar_version=bar.version,
            recommendation="collect more paper trades",
        )

    if win_rate < required_wr:
        return _block(
            signal,
            BlockReason.BELOW_BAR,
            f"fp-adjusted win rate {win_rate:.4f} < required {required_wr:.4f} "
            f"(bar {bar.min_win_rate:.4f}, best-of-{n})",
            bar_version=bar.version,
            recommendation="below bar; continue paper observation",
        )

    if max_drawdown > bar.max_drawdown:
        return _block(
            signal,
            BlockReason.BELOW_BAR,
            f"max drawdown {max_drawdown:.4f} > bar {bar.max_drawdown:.4f}",
            bar_version=bar.version,
            recommendation="drawdown exceeds bar; re-derive or stand down",
        )

    return GateDecision(
        signal=signal,
        outcome=Outcome.PASS,
        reason=None,
        detail=(
            f"clears bar {bar.version} on {trade_count:.0f} trades, "
            f"win_rate {win_rate:.4f} >= {required_wr:.4f}, "
            f"max_dd {max_drawdown:.4f} <= {bar.max_drawdown:.4f}"
        ),
        bar_version=bar.version,
        recommendation="DRY-RUN: paper bar met; eligible for demo nomination (S3)",
    )


def evaluate(
    evidence: EvidenceSet,
    registry: BarRegistry,
    *,
    now: datetime,
) -> GateDecision:
    """Evaluate against whichever version the registry says is ACTIVE."""
    return evaluate_evidence_against_bar(evidence, registry.active_bar(), now=now)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _block(
    signal: SignalRef,
    reason: BlockReason,
    detail: str,
    *,
    bar_version: str | None = None,
    recommendation: str,
) -> GateDecision:
    return GateDecision(
        signal=signal,
        outcome=Outcome.BLOCK,
        reason=reason,
        detail=detail,
        bar_version=bar_version,
        recommendation=recommendation,
    )


def make_temporal_contract(**overrides: object) -> TemporalContract:
    """Build a temporal contract for tests/tools, defaulting placeholders to None.

    Placeholders stay unbound unless a caller names them. There is no default
    heartbeat number and no default TTL — inventing them here would be exactly
    the NFR-3 violation the spec forbids.
    """
    return TemporalContract(**overrides)  # type: ignore[arg-type]


def elapsed(seconds: float) -> timedelta:
    """Small readability helper for temporal test fixtures."""
    return timedelta(seconds=seconds)


__all__ = [
    "BarRegistry",
    "RatificationError",
    "evaluate",
    "evaluate_evidence_against_bar",
    "make_temporal_contract",
    "elapsed",
    "BarVersion",
]
