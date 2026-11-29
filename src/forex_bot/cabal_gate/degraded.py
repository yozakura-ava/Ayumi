"""degraded.py — GATE-8 degraded-evidence discipline.

When the engine's extension factors are neutral, the pipeline still runs and
still publishes numbers; it just stops *discriminating*. That is the dangerous
failure mode, because everything looks healthy and a bar derived from it looks
ordinary.

GATE-8 therefore imposes two obligations, and this module owns both:

1. **Degradation is named, never merely flagged.** A case carries the silent
   factors (:class:`DegradedReport.case_factors`), not a boolean. A flag that
   does not say *which* factors are muted cannot be acted on, and tends to be
   waved through.
2. **A bar fitted on muted data needs Owner's knowing grant.** A bar derived
   from degraded-engine data may be ratified only with an explicit
   ``degraded-ratification: true``. The flag is never inferred from the data,
   never defaulted, and never set by the gate itself — the grant is Owner's,
   recorded (enforced in :meth:`cabal_gate.bar.BarRegistry.ratify`).

The third piece is the **re-derivation trigger**: when the EI proxy fix (card
91743dc1) lands, re-derivation from non-degraded data becomes mandatory. That
is encoded here as a pure predicate plus a marking helper so the transition is
one auditable line rather than a judgement call spread across callers.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace

from .types import BarVersion, BlockReason, GateDecision, Outcome, SignalRef

#: The card tracking the EI proxy fix. When it lands, degraded-derived bars must
#: be re-derived from non-degraded data (GATE-8).
PROXY_FIX_CARD = "91743dc1"

#: The literal field name Owner grants (spec §3 GATE-8).
DEGRADED_RATIFICATION_FIELD = "degraded-ratification"


@dataclass(frozen=True)
class DegradedReport:
    """The engine's degradation state, with the silent factors named.

    ``factors`` empty means the engine is healthy. Non-empty means degraded and
    says which factors are silent. There is no "degraded but unknown" state:
    a caller that knows something is wrong but not what is exactly the case the
    spec is trying to catch.
    """

    factors: tuple[str, ...] = ()
    source: str = "engine-health"

    @property
    def is_degraded(self) -> bool:
        return bool(self.factors)

    def case_factors(self) -> tuple[str, ...] | None:
        """The value the GATE-5 case carries: ``None`` when healthy.

        ``None`` is deliberately distinct from an empty tuple — the case
        contract refuses a degraded case that names no factors.
        """
        return self.factors if self.is_degraded else None

    def render(self) -> str:
        if not self.is_degraded:
            return "none (engine healthy)"
        return ", ".join(self.factors)


def assess_engine_health(
    silent_factors: Sequence[str] = (),
    *,
    source: str = "engine-health",
) -> DegradedReport:
    """Build a :class:`DegradedReport` from the observed silent factors.

    Factors are de-duplicated and order-preserved so the same degradation always
    renders identically — an audit record that reorders on every read is not
    reconstructable (NFR-4).
    """
    seen: dict[str, None] = {}
    for factor in silent_factors:
        name = str(factor).strip()
        if name:
            seen.setdefault(name, None)
    return DegradedReport(factors=tuple(seen), source=source)


def degraded_ratification_missing(bar: BarVersion) -> bool:
    """True when this bar needs Owner's explicit grant and does not carry it."""
    return bar.derived_from_degraded and not bar.degraded_ratification


def rederivation_required(bar: BarVersion, *, proxy_fix_landed: bool) -> bool:
    """The GATE-8 re-derivation trigger, as a pure predicate.

    Mandated re-derivation happens when both hold: the bar was derived from
    degraded-engine data, and the proxy fix has landed so non-degraded data is
    now obtainable. Before the fix lands the degraded bar is the best available
    (subject to the ratification grant); after it lands, continuing to govern
    on muted data is no longer defensible.
    """
    return bool(bar.derived_from_degraded and proxy_fix_landed)


def mark_rederivation_required(bar: BarVersion, *, proxy_fix_landed: bool) -> BarVersion:
    """Return the bar marked for mandatory re-derivation when the trigger fires.

    A no-op replacement is returned when the trigger does not fire, so callers
    can apply this unconditionally without a branch.
    """
    if not rederivation_required(bar, proxy_fix_landed=proxy_fix_landed):
        return bar
    return replace(bar, requires_rederivation=True)


def evaluate_degraded_state(
    bar: BarVersion | None,
    report: DegradedReport,
    *,
    signal: SignalRef,
    proxy_fix_landed: bool = False,
) -> GateDecision | None:
    """Return a blocking decision when degradation blocks, else ``None``.

    Two independent reasons, checked in order:

    * the proxy fix has landed and the active bar is degraded-derived, so
      re-derivation is mandatory (``re-derivation-required``);
    * the bar is degraded-derived with no ratification grant on record, meaning
      Owner's knowing flag was never given (``bar-unratified`` — the same
      refusal a PENDING bar gets, because the grant is the load-bearing part).
    """
    if bar is None:
        return None

    if rederivation_required(bar, proxy_fix_landed=proxy_fix_landed):
        return GateDecision(
            signal=signal,
            outcome=Outcome.BLOCK,
            reason=BlockReason.RE_DERIVATION_REQUIRED,
            detail=(
                f"bar {bar.version} was derived from degraded-engine data "
                f"(silent factors: {', '.join(bar.degraded_factors) or 'unnamed'}) and the "
                f"proxy fix {PROXY_FIX_CARD} has landed; re-derivation from non-degraded "
                "data is mandatory"
            ),
            bar_version=bar.version,
            recommendation=f"re-derive the bar from non-degraded data (fix card {PROXY_FIX_CARD})",
        )

    if degraded_ratification_missing(bar):
        return GateDecision(
            signal=signal,
            outcome=Outcome.BLOCK,
            reason=BlockReason.BAR_UNRATIFIED,
            detail=(
                f"bar {bar.version} was derived from degraded-engine data "
                f"(silent factors: {', '.join(bar.degraded_factors) or 'unnamed'}) and carries "
                f"no {DEGRADED_RATIFICATION_FIELD} grant"
            ),
            bar_version=bar.version,
            recommendation="re-derive from non-degraded data, or seek owner's explicit knowing grant",
        )

    return None


__all__ = [
    "DEGRADED_RATIFICATION_FIELD",
    "PROXY_FIX_CARD",
    "DegradedReport",
    "assess_engine_health",
    "degraded_ratification_missing",
    "evaluate_degraded_state",
    "mark_rederivation_required",
    "rederivation_required",
]
