"""Promotion-rule v1.0 admission gate — demo roster -> FTMO strict-gate track.

Card 8a6bfa72 (sprint 2026-11-26-ava-ftmo-dreaming P4-C2, MOCK-ONLY).

Implements the signed promotion rule v1.0 from
``docs/decisions/demo-tournament-promotion-rule-draft-2026-11-18.md``
(SIGNED v1.0 2026-11-18; Revisit #1 UPHELD all knobs 2026-11-23).  A
candidate is promoted from the demo roster into the FTMO strict-gate
track only when ALL hard gates hold:

1. Demo survival: >= ``SURVIVAL_DAYS_MIN`` demo trading days on the live
   roster, with the breach-day tolerance applied (a daily-loss-limit hit
   IS a breach-day — computed by
   :func:`risk.ftmo_practice_overlay.is_breach_day`; 2 breach-days in a
   window = fail, tolerance is 1).
2. Rank within family: top half of the candidate's family
   (kz-adx / dc-rsi) by demo PF over the survival window —
   family-relative, not global.  The cutoff is the floor of half the
   family size; the floor's small-family edge case is documented in the
   decision doc (revisit split to its own card) and is applied as
   written, with the rank arithmetic reported in the refusal data.
3. Costed-PF >= 1.0 is a tie-break PREFERENCE (not a gate) and is
   carried on the decision as data only.
4. Tournament pass (strict gate): >= ``TOURNAMENT_WINDOWS_REQUIRED`` of
   ``TOURNAMENT_WINDOWS_TOTAL`` windows AND the overall tournament pass.
   A missing tournament record is a refusal — absence is not a pass.

INTERIM GATED STATE: the demo roster has been live since ~2026-11-18, so
no candidate can reach the survival floor before ~2026-12-08.  The
FTMO-PRACTICE account therefore STARTS GATED:
:const:`STATE_GATED_NO_QUALIFIED_CANDIDATES` is a named, machine-readable
result state (with per-candidate refusal data) — an honest interim
state, not an exception.

Structural rule (mock-only re-scope): pure decision logic over an
injected candidate record; no roster, broker, or network dependency.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

__all__ = [
    "PROMOTION_RULE_VERSION",
    "SURVIVAL_DAYS_MIN",
    "BREACH_DAYS_ALLOWED",
    "TOURNAMENT_WINDOWS_REQUIRED",
    "TOURNAMENT_WINDOWS_TOTAL",
    "FAMILIES",
    "STATE_GATED_NO_QUALIFIED_CANDIDATES",
    "STATE_QUALIFIED_CANDIDATES_AVAILABLE",
    "GATE_SURVIVAL",
    "GATE_BREACH_TOLERANCE",
    "GATE_FAMILY_RANK",
    "GATE_TOURNAMENT",
    "PromotionCandidate",
    "GateRefusal",
    "AdmissionDecision",
    "PracticeAdmissionReport",
    "family_rank_cutoff",
    "evaluate_candidate",
    "evaluate_practice_account_admission",
]


# ─────────────────────────────────────────────────────────────────────────────
# Signed rule knobs (promotion-rule v1.0 — decision doc §1 + Revisit #1)
# ─────────────────────────────────────────────────────────────────────────────

PROMOTION_RULE_VERSION = "v1.0"

#: §1 gate 1 — demo survival floor (roster live ~2026-11-18; earliest
#: eligibility ~2026-12-08; Revisit #1 KEEP 20).
SURVIVAL_DAYS_MIN = 20

#: §1 gate 1 — breach-day tolerance per window (a daily-loss-limit hit IS
#: a breach-day; tolerance 1, so 2 breach-days = fail; Revisit #1 KEEP 1).
BREACH_DAYS_ALLOWED = 1

#: §1 gate 4 — tournament windows (Revisit #1 KEEP >=3/5 + overall pass).
TOURNAMENT_WINDOWS_REQUIRED = 3
TOURNAMENT_WINDOWS_TOTAL = 5

#: §1 gate 2 — promotion-rule families (family-relative rank).
FAMILIES = ("kz-adx", "dc-rsi")

# ── Named result states ──────────────────────────────────────────────────────

#: Interim state: no candidate currently qualifies — the practice account
#: trades nothing (started gated; roster live ~2026-11-18).
STATE_GATED_NO_QUALIFIED_CANDIDATES = "GATED_NO_QUALIFIED_CANDIDATES"

#: At least one candidate currently qualifies for the strict-gate track.
STATE_QUALIFIED_CANDIDATES_AVAILABLE = "QUALIFIED_CANDIDATES_AVAILABLE"

# ── Gate identifiers (surface in refusal data) ──────────────────────────────

GATE_SURVIVAL = "demo_survival"
GATE_BREACH_TOLERANCE = "breach_tolerance"
GATE_FAMILY_RANK = "family_rank"
GATE_TOURNAMENT = "tournament"


# ─────────────────────────────────────────────────────────────────────────────
# Injected candidate record (testable without any roster dependency)
# ─────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class PromotionCandidate:
    """A demo-roster candidate as the admission gate consumes it.

    ``breach_days`` counts daily-loss-limit hit days in the survival
    window (overlay's :func:`is_breach_day` is the counter's predicate).
    ``tournament_*`` is ``None`` when no tournament record exists —
    which is a refusal, never a pass.  ``costed_pf`` is §1 gate 3
    preference data and is NOT a gate.
    """

    strategy_id: str
    family: str
    demo_days_survived: int
    breach_days: int
    family_size: int
    family_rank_by_pf: int  # 1 = best in family by demo PF
    tournament_windows_passed: int | None = None
    tournament_windows_total: int | None = None
    tournament_overall_pass: bool | None = None
    costed_pf: float | None = None

    def __post_init__(self) -> None:
        if not self.strategy_id:
            raise ValueError("strategy_id must be non-empty")
        if not self.family:
            raise ValueError("family must be non-empty")
        if self.demo_days_survived < 0:
            raise ValueError(f"demo_days_survived must be >= 0, got {self.demo_days_survived}")
        if self.breach_days < 0:
            raise ValueError(f"breach_days must be >= 0, got {self.breach_days}")
        if self.family_size < 1:
            raise ValueError(f"family_size must be >= 1, got {self.family_size}")
        if not 1 <= self.family_rank_by_pf <= self.family_size:
            raise ValueError(
                f"family_rank_by_pf must be in [1, family_size], got "
                f"{self.family_rank_by_pf} with family_size {self.family_size}"
            )
        if (self.tournament_windows_passed is None) != (self.tournament_windows_total is None):
            raise ValueError(
                "tournament_windows_passed and tournament_windows_total must be "
                "set together (a partial tournament record is a data error)"
            )


# ─────────────────────────────────────────────────────────────────────────────
# Verdict types (refusal reasons are data, never exceptions)
# ─────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class GateRefusal:
    """One failed gate: which gate, observed vs required, and detail."""

    gate: str
    observed: object
    required: object
    detail: str = ""


@dataclass(frozen=True)
class AdmissionDecision:
    """Per-candidate admission outcome under promotion-rule v1.0."""

    strategy_id: str
    admitted: bool
    refusals: tuple[GateRefusal, ...]
    rule_version: str
    preferences: dict[str, float | None]  # §1 gate 3 tie-break data, NOT a gate


@dataclass(frozen=True)
class PracticeAdmissionReport:
    """Account-level admission state over a candidate set."""

    state: str
    admitted_strategy_ids: tuple[str, ...]
    decisions: tuple[AdmissionDecision, ...]
    rule_version: str


# ─────────────────────────────────────────────────────────────────────────────
# Gate evaluation
# ─────────────────────────────────────────────────────────────────────────────
def family_rank_cutoff(family_size: int) -> int:
    """Top-half cutoff by the signed rule: floor(family_size / 2).

    Floor semantics are the documented edge case (decision doc
    Revisit #1: a small family structurally caps promotion; the floor
    amendment is split to its own card — applied here as written, and
    reported in the gate's refusal data).
    """
    if family_size < 1:
        raise ValueError(f"family_size must be >= 1, got {family_size}")
    return family_size // 2


def evaluate_candidate(candidate: PromotionCandidate) -> AdmissionDecision:
    """Run every hard gate; collect ALL refusal reasons as data."""
    refusals: list[GateRefusal] = []

    # Gate 1a — survival floor.
    if candidate.demo_days_survived < SURVIVAL_DAYS_MIN:
        refusals.append(
            GateRefusal(
                GATE_SURVIVAL,
                candidate.demo_days_survived,
                SURVIVAL_DAYS_MIN,
                f"demo survival {candidate.demo_days_survived}d below the {SURVIVAL_DAYS_MIN}d floor",
            )
        )

    # Gate 1b — breach-day tolerance (a daily-loss hit IS a breach-day).
    if candidate.breach_days > BREACH_DAYS_ALLOWED:
        refusals.append(
            GateRefusal(
                GATE_BREACH_TOLERANCE,
                candidate.breach_days,
                BREACH_DAYS_ALLOWED,
                f"{candidate.breach_days} breach-days in the window exceeds the "
                f"tolerance of {BREACH_DAYS_ALLOWED} (2 = fail)",
            )
        )

    # Gate 2 — top-half family rank by demo PF (floor cutoff, reported).
    cutoff = family_rank_cutoff(candidate.family_size)
    if candidate.family_rank_by_pf > cutoff:
        refusals.append(
            GateRefusal(
                GATE_FAMILY_RANK,
                {
                    "rank": candidate.family_rank_by_pf,
                    "family_size": candidate.family_size,
                    "cutoff": cutoff,
                },
                "rank <= cutoff (top half, floor semantics)",
                "family-relative rank by demo PF; floor cutoff applied as signed",
            )
        )

    # Gate 4 — tournament pass (strict gate).  Absence is NOT a pass.
    if (
        candidate.tournament_windows_passed is None
        or candidate.tournament_windows_total is None
        or candidate.tournament_overall_pass is None
    ):
        refusals.append(
            GateRefusal(
                GATE_TOURNAMENT,
                "no_record",
                (
                    f">={TOURNAMENT_WINDOWS_REQUIRED}/{TOURNAMENT_WINDOWS_TOTAL} "
                    "windows + overall pass"
                ),
                "no tournament record — absence is not a pass",
            )
        )
    else:
        if candidate.tournament_overall_pass is not True:
            refusals.append(
                GateRefusal(
                    GATE_TOURNAMENT,
                    {
                        "windows_passed": candidate.tournament_windows_passed,
                        "windows_total": candidate.tournament_windows_total,
                        "overall_pass": candidate.tournament_overall_pass,
                    },
                    "overall tournament pass",
                    "overall tournament result is not a pass",
                )
            )
        elif candidate.tournament_windows_passed < TOURNAMENT_WINDOWS_REQUIRED:
            refusals.append(
                GateRefusal(
                    GATE_TOURNAMENT,
                    {
                        "windows_passed": candidate.tournament_windows_passed,
                        "windows_total": candidate.tournament_windows_total,
                    },
                    (
                        f">={TOURNAMENT_WINDOWS_REQUIRED}/{TOURNAMENT_WINDOWS_TOTAL} windows"
                    ),
                    "insufficient tournament windows passed",
                )
            )

    return AdmissionDecision(
        strategy_id=candidate.strategy_id,
        admitted=not refusals,
        refusals=tuple(refusals),
        rule_version=PROMOTION_RULE_VERSION,
        preferences={"costed_pf": candidate.costed_pf},
    )


def evaluate_practice_account_admission(
    candidates: Sequence[PromotionCandidate],
) -> PracticeAdmissionReport:
    """Account-level admission state for the FTMO-PRACTICE track.

    With zero qualified candidates the report carries
    :const:`STATE_GATED_NO_QUALIFIED_CANDIDATES` and the full
    per-candidate refusal data — the honest interim state while the
    roster ages toward the survival floor (~2026-12-08), not an
    exception.
    """
    decisions = tuple(evaluate_candidate(candidate) for candidate in candidates)
    admitted = tuple(d.strategy_id for d in decisions if d.admitted)
    state = (
        STATE_QUALIFIED_CANDIDATES_AVAILABLE
        if admitted
        else STATE_GATED_NO_QUALIFIED_CANDIDATES
    )
    return PracticeAdmissionReport(
        state=state,
        admitted_strategy_ids=admitted,
        decisions=decisions,
        rule_version=PROMOTION_RULE_VERSION,
    )
