"""Unified confidence scoring — core types (spec slice I1).

Normative source: ``docs/specs/confidence-unification-scoring-abstraction.md``
(v1.1): field lists §4.2-4.6, sentinel rules §5.1, PBO tier vocabulary §5.2,
aggregation rules §5.3, I1 acceptance criteria §9.

Import convention (spec §4.1): top-level form — ``from scoring.unified_score
import ...`` with ``src/forex_bot/`` on ``sys.path`` (mirrors
``confidence/__init__.py``).  This module imports nothing from ``tournament/``
or ``backtest/``, and per the §5.2 hard requirement / §8 M3 guard it must
never import or call the legacy overfit predicate at ``srf/pbo.py:47`` or
``backtest/cpcv.py:216`` — the AST-walk guard test enforces this.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final, Literal, Sequence

# ── §4.2 type declarations (v1.2, Rin R5) ───────────────────────────────────
# Distinct vocabulary types, NOT bare ``str`` (§5.1 ban, M2): a validator sees
# the membership, and coercion to a free-form string is a type error.

TierLabel = Literal["PROMOTE", "CONDITIONAL", "REJECT", "NOT_APPLICABLE"]
ValiditySource = Literal["cscv", "cpcv", "NOT_APPLICABLE"]

# §5.1 sentinel — adopts the already-mirrored repo convention
# (``factory/validation_runner.py`` PBO_CEILING_NOT_APPLICABLE,
# ``backtest/cpcv.py`` CPCV_NOT_APPLICABLE) instead of inventing a third one.
NOT_APPLICABLE: Final[TierLabel] = "NOT_APPLICABLE"

# §5.2 threshold constants (Owner Q2 — baked in, non-negotiable).
PBO_TIER_PROMOTE_MAX: Final[float] = 0.30
PBO_TIER_CONDITIONAL_MAX: Final[float] = 0.50


def pbo_tier(pbo: float | None) -> TierLabel:
    """Map a PBO value onto the §5.2 tier vocabulary — single source of truth.

    Half-open intervals with reject winning at the shared boundary (§5.2
    resolution): ``pbo == 0.50 -> "REJECT"`` even though both legacy
    producer-level predicates return ``False`` there (they compare with a
    strict ``>`` at a 0.5 default).  A missing PBO (``None``) returns the
    §5.1 ``NOT_APPLICABLE`` sentinel — it never raises and is never
    zero-filled.  Inputs are expected in ``[0.0, 1.0]`` (§4.5 units).

    Slice I3 carry-forward (card bea64eb3 edge case 5): out-of-domain
    inputs are **validated**, never silently tiered — §4.5 units make
    ``[0.0, 1.0]`` the domain, and a negative PBO would otherwise sail
    through ``pbo < PBO_TIER_PROMOTE_MAX`` as ``PROMOTE``.  Producers
    that break the contract fail here, loudly.
    """
    if pbo is None:
        return NOT_APPLICABLE
    # Chained comparison: NaN fails it (nan <= x is False) and raises too —
    # an NaN PBO must not silently fall through to REJECT.
    if not (0.0 <= pbo <= 1.0):
        raise ValueError(
            f"pbo out of domain: {pbo!r} — §4.5 units are [0.0, 1.0]; "
            "fix the producer, never tier the defect silently"
        )
    if pbo < PBO_TIER_PROMOTE_MAX:
        return "PROMOTE"
    if pbo < PBO_TIER_CONDITIONAL_MAX:
        return "CONDITIONAL"
    return "REJECT"


def block_rate(gates_passed: Sequence[str], gates_failed: Sequence[str]) -> float | None:
    """§5.3 block rate with the C2-corrected formula.

    ``len(gates_failed) / (len(gates_passed) + len(gates_failed))`` — all
    gates passed yields ``0.0``; all gates failed yields ``1.0``.  A zero
    denominator (no gates at all) yields ``None`` — never ``0.0``, never
    ``1.0`` (§5.3: a denominator of zero yields ``None``/``NOT_APPLICABLE``).
    """
    denominator = len(gates_passed) + len(gates_failed)
    if denominator == 0:
        return None
    return len(gates_failed) / denominator


def classify_dsr_pvalue(dsr_pvalue: float) -> bool:
    """§4.6(a) / §8 M4: classify a legacy ``ValidationVerdict.dsr_pvalue``.

    The legacy producer defaults ``dsr_pvalue`` to ``1.0`` when DSR was never
    computed, so "never computed" and "computed to exactly 1.0" are
    indistinguishable there.  Per M4 the retired ``1.0`` sentinel classifies
    as *not computed* (``False``); any other value classifies as computed
    (``True``).  The accepted false-negative for a genuine ``1.0`` measurement
    is M4's stated cost, not a defect of this classifier.
    """
    return dsr_pvalue != 1.0


@dataclass(frozen=True)
class SignalAxis:
    """§4.3 — signal-time confidence (per live bar / candidate setup).

    Fields mirror ``ConfidenceResult`` exactly — no invented fields.
    Grounding note (§4.3): the producer returns ``final_score=0.0``
    immediately on the first failing gate, so ``final_score == 0.0`` does not
    mean "zero confidence" — ``blocked`` and ``gates_failed`` are mandatory
    companions.
    """

    final_score: float
    strategy_score: float
    confluence_boost: float
    gates_passed: list[str]
    gates_failed: list[str]
    blocked: bool
    block_reason: str

    @property
    def final_score_is_blocked_impostor(self) -> bool:
        """§4.3 optional guard, with the spec-mandated exact formula.

        MUST be ``blocked or final_score == 0.0``, never a bare read of
        either term alone.
        """
        return self.blocked or self.final_score == 0.0


@dataclass(frozen=True)
class MetaAxis:
    """§4.4 — ML meta-confidence (calibrated probability, aggregated to cell).

    ``meta_probability_mean`` is the calibrated ``P(win | features)`` mean;
    ``primary_confidence_mean`` is the primary model's opinion of its own
    trade.  They are distinct and must never be substituted for each other
    (§4.4).
    """

    meta_probability_mean: float
    meta_probability_p10: float
    n_trades_scored: int
    brier_score: float
    primary_confidence_mean: float


@dataclass(frozen=True)
class ValidityAxis:
    """§4.5 — PBO / CPCV / DSR backtest validity (per study, never per trade).

    ``pbo`` is higher-is-WORSE while ``dsr_pvalue`` is higher-is-better —
    opposite signs inside one axis (§4.5).  Field list is the §4.5 table plus
    the §4.6 siblings: ``dsr`` and ``dsr_pvalue`` each carry their own
    computed flag (§4.6c — neither may substitute for the other), and
    ``pbo_absent_cause`` explains an absent PBO value (§4.6d, ``"PBO_PRESENT"``
    while a value exists).
    """

    pbo: float
    pbo_ci_lower: float
    pbo_ci_upper: float
    pbo_tier: TierLabel
    dsr: float
    dsr_pvalue: float
    n_trials_cell: int
    cpcv_n_paths: int
    validity_source: ValiditySource
    # §4.6 additions, defaulted per the §7.2 schema conventions.
    dsr_computed: bool | None = None
    dsr_pvalue_computed: bool | None = None
    pbo_absent_cause: str = "PBO_PRESENT"

    def __post_init__(self) -> None:
        # M4: an unspecified computed flag is derived from the legacy-sentinel
        # classification (single source: classify_dsr_pvalue).  An explicitly
        # supplied flag is never overwritten.
        if self.dsr_pvalue_computed is None:
            object.__setattr__(
                self, "dsr_pvalue_computed", classify_dsr_pvalue(self.dsr_pvalue)
            )


@dataclass(frozen=True)
class UnifiedCellScore:
    """§4.2 — one frozen record per ``(strategy_id, symbol, timeframe)`` cell.

    Container, not a number: deliberately no ``score``/``confidence``/
    ``composite`` scalar exists on this record (G2).  Frozen because every
    field is a recorded observation, never mutated after emission.
    """

    signal_axis: SignalAxis
    meta_axis: MetaAxis
    validity_axis: ValidityAxis


# ── Slice I3 (card bea64eb3): ValidationVerdict → §7.2 validity columns ────
# §7.1 places the producer→axes adapter in THIS module.  It is duck-typed on
# the ``ValidationVerdict`` field surface (``factory/validation_runner.py
# :171-207``) and deliberately import-free: ``unified_score`` must not pull
# the factory package (heavy transitive import chain), and the factory must
# not need ``tournament`` to emit axis columns.

#: §4.6d — ``pbo_absent_cause`` while a PBO value exists (the one value the
#: spec names verbatim).
PBO_ABSENT_CAUSE_PRESENT: Final[str] = "PBO_PRESENT"

#: §4.6d cause (i) — params empty ⇒ PBO never attempted.  Producer-visible
#: signal: ``ValidationVerdict.pbo_tier_ceiling == "N/A"`` (the ``:200``
#: default; §8 M5 normalizes that spelling at this adapter boundary).
PBO_ABSENT_CAUSE_NOT_OPTUNA_DERIVED: Final[str] = "NOT_OPTUNA_DERIVED"

#: §4.6d causes (ii)+(iii) — insufficient data / fewer than 2 trials.  The
#: current producer collapses both onto ``pbo_tier_ceiling ==
#: "NOT_APPLICABLE"`` (``validation_runner.py:116``
#: ``PBO_CEILING_NOT_APPLICABLE``: the CSCV matrix needs ≥2 recorded
#: trials).  Splitting them is a producer fix, not an adapter guess.
PBO_ABSENT_CAUSE_INSUFFICIENT_TRIALS: Final[str] = "INSUFFICIENT_TRIALS"

#: The §7.2 Validity-column surface the verdict adapter emits — the exact
#: key set spec §7.2.1 maps for the ``ValidationVerdict`` producer: the NEW
#: Validity columns plus the two REUSED stamps (``dsr_pvalue``,
#: ``n_trials_cell``) and the §7.2 schema marker.  Pinned by name in the I3
#: mapping tests; anything outside this set is a mapping defect, not a
#: column.
VERDICT_VALIDITY_COLUMNS: Final[frozenset[str]] = frozenset({
    "pbo_value",
    "pbo_ci_lower",
    "pbo_ci_upper",
    "pbo_tier",
    "pbo_absent_cause",
    "validity_source",
    "dsr_value",
    "dsr_computed",
    "dsr_pvalue",
    "dsr_pvalue_computed",
    "n_trials_cell",
    "cpcv_n_paths",
    "validity_schema_version",
})


def pbo_absent_cause_for(*, pbo_present: bool, pbo_tier_ceiling: str | None) -> str:
    """Route a verdict's PBO absence onto the §4.6d ``pbo_absent_cause``.

    ``ValidationVerdict.pbo_score = None`` collapses three distinct §4.6d
    causes; the verdict's own ``pbo_tier_ceiling`` sentinel carries which
    one.  A ``None`` PBO whose ceiling names neither absence sentinel is a
    malformed producer state — §5.1: an Absent value without a cause must
    **fail validation rather than render**, so this raises.
    """
    if pbo_present:
        return PBO_ABSENT_CAUSE_PRESENT
    if pbo_tier_ceiling == "N/A":
        # §8 M5: the legacy "N/A" spelling normalizes HERE, at the adapter
        # boundary — it never reaches a scorecard column.
        return PBO_ABSENT_CAUSE_NOT_OPTUNA_DERIVED
    if pbo_tier_ceiling == NOT_APPLICABLE:
        return PBO_ABSENT_CAUSE_INSUFFICIENT_TRIALS
    raise ValueError(
        f"pbo absent but pbo_tier_ceiling={pbo_tier_ceiling!r} carries no "
        "known absence sentinel (expected 'N/A' or 'NOT_APPLICABLE') — "
        "§5.1: an absent value without a determinable cause must fail, "
        "never render"
    )


def verdict_validity_columns(verdict: Any) -> dict[str, Any]:
    """§7.1 adapter (slice I3): a ``ValidationVerdict``'s §7.2 columns.

    Reads exactly four producer fields — ``pbo_score``,
    ``pbo_tier_ceiling``, ``dsr_pvalue``, ``n_trials_used`` — and emits
    :data:`VERDICT_VALIDITY_COLUMNS` under §5.1 sentinel discipline:

    * absent PBO stays ``None`` with a routed ``pbo_absent_cause`` (never
      zero-filled); ``pbo_tier`` is ``NOT_APPLICABLE`` unless PBO exists;
    * out-of-domain PBO raises (via :func:`pbo_tier`) — the defect is
      routed, never tiered (card bea64eb3 edge case 5);
    * the legacy ``dsr_pvalue == 1.0`` sentinel classifies as
      ``dsr_pvalue_computed=False`` (§4.6a / §8 M4) while the raw value
      still travels on the REUSED ``dsr_pvalue`` column;
    * §4.5 fields with no source on the verdict (``pbo_ci_*`` — the CI
      lives on ``PBOScore`` and the verdict transports only the point
      estimate; ``dsr_value``/``cpcv_n_paths`` — CPCV surfaces) emit
      ``None``, and verdict fields with **no** §4.3-4.5 mapping (``tier``,
      WF aggregates, cost snapshot, diagnostics, ``ran_at``) are simply
      never read — nothing is invented;
    * ``validity_schema_version`` bumps to ``"1.0"`` — a producer attached
      axis data (§8 M2), which is exactly what makes the row non-legacy.
    """
    pbo = verdict.pbo_score
    cause = pbo_absent_cause_for(
        pbo_present=pbo is not None,
        pbo_tier_ceiling=verdict.pbo_tier_ceiling,
    )
    return {
        "pbo_value": pbo,
        # §4.5: PBOScore carries the CI; ValidationVerdict transports only
        # the point estimate, so the CI columns are honestly absent here.
        "pbo_ci_lower": None,
        "pbo_ci_upper": None,
        "pbo_tier": pbo_tier(pbo),
        "pbo_absent_cause": cause,
        # The runner's only PBO producer is CSCV (``_compute_pbo`` →
        # ``srf.pbo.compute_pbo``); a CPCV-backed verdict would need to
        # carry its own provenance to say otherwise.
        "validity_source": "cscv" if pbo is not None else NOT_APPLICABLE,
        "dsr_value": None,
        "dsr_computed": None,
        "dsr_pvalue": verdict.dsr_pvalue,
        "dsr_pvalue_computed": classify_dsr_pvalue(verdict.dsr_pvalue),
        "n_trials_cell": verdict.n_trials_used,
        "cpcv_n_paths": None,
        "validity_schema_version": "1.0",
    }
