"""Six-dimension scoring rubric (§5.2) with calibration-mode gate.

Dimensions and weights:
    mechanism_clarity   0.20
    evidence_diversity  0.25
    regime_coverage_fit 0.15
    orthogonality       0.15
    kill_observability  0.10
    freshness           0.15

Promotion thresholds:
    score >= 0.65            -> auto-promote (BLOCKED in calibration mode)
    0.40 <= score < 0.65     -> human-gate lane
    score <  0.40            -> re-score / kill

Wave 1 is calibration mode by default: ``calibration_mode=True`` means the
auto-promote path always returns ``HUMAN_GATE`` (never promotes), and every
score records ``calibration=True`` so the W1->W2 gate evidence (rank
agreement on the 10 hand-written ``docs/edges/`` briefs) is auditable.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass
from typing import Iterable

from forex_bot.hopper.brief_schema import Brief

WEIGHTS = {
    "mechanism_clarity": 0.20,
    "evidence_diversity": 0.25,
    "regime_coverage_fit": 0.15,
    "orthogonality": 0.15,
    "kill_observability": 0.10,
    "freshness": 0.15,
}

AUTO_PROMOTE_THRESHOLD = 0.65
HUMAN_GATE_THRESHOLD = 0.40

UNDER_SERVED_REGIMES = {"choppy", "ranging", "low-volatility", "transition"}
SATURATED_REGIMES = {"trending"}

_CITATION_RE = re.compile(
    r"https?://|\bdoi\b|\barxiv\b|\bssrn\b|et al\.|\(\d{4}\)",
    re.IGNORECASE,
)

# Walk-forward evidence substance: an above-breakeven profit-factor result
# with a real trade sample. Reweights evidence toward performance data and
# away from citation/prose density (2026-11-01 calibration finding: the
# citation-dense zero-trade kills outranked the only brief with live
# above-breakeven walk-forward evidence).
_WF_RESULT_RE = re.compile(
    r"\bPF\s*=\s*([\d.]+)"  # PF=2.25
    r"|\bprofit factor\b[^.\n]{0,40}?([\d.]+)"
    r"|\bmean_pf\b[^\n]{0,5}?([\d.]+)",
    re.IGNORECASE,
)
_TRADE_COUNT_RE = re.compile(
    r"(\d+)\s*(?:/\s*(\d+)\s*)?trades\b|\btrades\b[^.\n]{0,20}?(\d{2,})\b",
    re.IGNORECASE,
)

# Verdict red flags (2026-11-01 calibration finding): briefs whose own text
# declares a zero-trade outcome, a logical self-contradiction, or an
# author-side deprecation get a multiplicative penalty on the weighted
# total — prose quality must not rescue a dead hypothesis.
_ZERO_TRADE_RE = re.compile(
    r"\bzero trades\b|\b0 trades (?:across|in|over)\b|\bnever (?:trades?|fired?)\b",
    re.IGNORECASE,
)
_CONTRADICTION_RE = re.compile(
    r"\blogical contradiction\b|\bself-contradict\b|\bmark(?:ed)? deprecated\b"
    r"|\bno articulable edge\b|\bstop immediately\b|\bkill criteria already triggered\b",
    re.IGNORECASE,
)

ZERO_TRADE_PENALTY = 0.5
CONTRADICTION_PENALTY = 0.6
PENALTY_FLOOR = 0.3


@dataclass
class ScoreBreakdown:
    """Per-dimension scores plus the weighted total and triage band."""

    dims: dict[str, float]
    total: float
    band: str  # "auto_promote" | "human_gate" | "rescore_or_kill"
    calibration: bool
    promoted: bool

    def as_dict(self) -> dict:
        return {
            "dims": dict(self.dims),
            "total": round(self.total, 4),
            "band": self.band,
            "calibration": self.calibration,
            "promoted": self.promoted,
        }


# List-step recognition: bullet AND numbered enumerations (card 4bdde205
# item 2, G1a AC2 root cause). Edge-format briefs enumerate causal steps
# and kill criteria as numbered items ("1. **...**") — wave-1 intake
# included — so counting only ``-``/``*`` bullets scored every Edge
# brief's enumerations as prose and depressed mechanism/kill dimensions.
_NUM_STEP_RE = re.compile(r"^\d+[.)]\s")


def _list_steps(section: str) -> list[str]:
    """Enumeration lines (bullet or numbered, stripped) within a section."""
    return [
        ln.strip()
        for ln in section.splitlines()
        if ln.strip().startswith(("-", "*")) or _NUM_STEP_RE.match(ln.strip())
    ]


def _mechanism_clarity(text: str) -> float:
    """0.5 per explicit causal step (bullet or numbered item), up to 4 steps -> capped at 1.0."""
    section = _section_of(text, "MECHANISM")
    steps = _list_steps(section)
    return min(len(steps) * 0.5, 1.0)


def _evidence_diversity(text: str) -> float:
    """Evidence substance first, citation diversity second.

    2026-11-01 recalibration: the dimension is split 0.5/0.5 between
    (a) walk-forward substance — above-breakeven PF results over real
    trade samples — and (b) external citation diversity. Citation density
    alone caps at 0.5 so a prose-rich but evidence-free brief can no
    longer outrank a brief with actual above-breakeven results.
    """
    # (a) substance: scan the whole body — walk-forward results live in
    # verdict/status sections, not only EVIDENCE OUTSIDE BACKTEST.
    substance = 0.0
    pf_hits = []
    for m in _WF_RESULT_RE.finditer(text):
        raw = m.group(1) or m.group(2) or m.group(3)
        try:
            pf_hits.append(float(raw.rstrip(".")))
        except ValueError:
            continue
    above = [pf for pf in pf_hits if pf > 1.0]
    if above:
        substance = 0.5
        if max(above) >= 1.5:
            substance = min(0.5 + 0.10 * len(above), 1.0)
    elif pf_hits:
        substance = 0.10  # results reported, all at/below breakeven

    # (b) citation diversity, capped at 0.5.
    citations = 0.0
    section = _section_of(text, "EVIDENCE OUTSIDE BACKTEST")
    if section:
        if re.search(r"single[- ]source", section, re.IGNORECASE):
            citations = 0.05
        else:
            citations = min(len(_CITATION_RE.findall(section)) * 0.075, 0.5)
    return min(substance + citations, 1.0)


def _regime_coverage_fit(text: str) -> float:
    blob = text.lower()
    hits = [r for r in UNDER_SERVED_REGIMES if r in blob]
    if hits:
        return min(0.5 + 0.10 * len(hits), 1.0)
    if any(r in blob for r in SATURATED_REGIMES):
        return 0.30
    return 0.50


def _orthogonality(text: str, correlation: float | None) -> float:
    """Uses a supplied correlation to existing strategies when available."""
    if correlation is None:
        return 0.50  # unknown -> neutral mid, recorded as such
    if correlation < 0.4:
        return 1.0
    if correlation > 0.7:
        return 0.0
    return 0.5


def _kill_observability(text: str) -> float:
    section = _section_of(text, "KILL CRITERIA")
    if not section:
        return 0.0
    criteria = _list_steps(section)
    observable = [
        ln
        for ln in criteria
        if re.search(r"\d|wr |sharpe|pf|drawdown|trade count|date", ln, re.IGNORECASE)
    ]
    if len(criteria) >= 3 and len(observable) >= 3:
        return 1.0
    if len(criteria) >= 3:
        return 0.5
    return 0.25


def verdict_penalty(text: str) -> float:
    """Multiplicative penalty for declared-dead verdicts (floored at 0.30).

    Zero-trade outcomes and self-contradictory/author-deprecated verdicts
    are hard disqualifiers in spirit; the penalty makes sure no amount of
    prose quality lifts them into the human-gate band.
    """
    penalty = 1.0
    if _ZERO_TRADE_RE.search(text):
        penalty *= ZERO_TRADE_PENALTY
    if _CONTRADICTION_RE.search(text):
        penalty *= CONTRADICTION_PENALTY
    return max(penalty, PENALTY_FLOOR)


def _freshness(generated_at: str, now: _dt.datetime) -> float:
    try:
        gen = _dt.datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    except ValueError:
        return 0.25
    if gen.tzinfo is not None:
        now = now.astimezone(gen.tzinfo)
    days = max((now - gen).days, 0)
    if days <= 7:
        return 1.0
    if days <= 30:
        return 0.95
    if days <= 60:
        return 0.90
    return 0.25  # >60d: forced re-score or kill


def _section_of(text: str, title: str) -> str:
    m = re.search(
        r"^##\s+" + re.escape(title) + r"\s*$(.*?)(?=^##\s|\Z)",
        text,
        re.MULTILINE | re.IGNORECASE | re.DOTALL,
    )
    return m.group(1) if m else ""


def score_brief(
    brief: Brief,
    *,
    now: _dt.datetime | None = None,
    correlation: float | None = None,
    calibration_mode: bool = True,
) -> ScoreBreakdown:
    """Score a brief on the six dimensions and assign its triage band.

    In calibration mode (the Wave-1 default) the auto-promote band is
    downgraded to human_gate and ``promoted`` is always False.
    """
    now = now or _dt.datetime.now(_dt.timezone.utc)
    dims = {
        "mechanism_clarity": _mechanism_clarity(brief.body),
        "evidence_diversity": _evidence_diversity(brief.body),
        "regime_coverage_fit": _regime_coverage_fit(brief.body),
        "orthogonality": _orthogonality(brief.body, correlation),
        "kill_observability": _kill_observability(brief.body),
        "freshness": _freshness(brief.generated_at, now),
    }
    total = sum(dims[k] * WEIGHTS[k] for k in WEIGHTS)
    total *= verdict_penalty(brief.body)
    band = triage_band(total)
    promoted = False
    if calibration_mode:
        # Wave-1 calibration: promotion gate is closed. Record what WOULD
        # have auto-promoted (band override) but never promote.
        if band == "auto_promote":
            band = "human_gate"
    else:
        promoted = band == "auto_promote"
    return ScoreBreakdown(
        dims=dims,
        total=total,
        band=band,
        calibration=calibration_mode,
        promoted=promoted,
    )


def triage_band(score: float) -> str:
    if score >= AUTO_PROMOTE_THRESHOLD:
        return "auto_promote"
    if score >= HUMAN_GATE_THRESHOLD:
        return "human_gate"
    return "rescore_or_kill"


def rank_agreement(human_ranking: Iterable[str], machine_ranking: Iterable[str]) -> float:
    """Fraction of adjacent pairs in the human ranking preserved by the machine.

    This is the W1->W2 gate metric (>= 0.80 rank agreement, no good/bad
    inversions). Good/bad inversion check: if the human top half and bottom
    half overlap in the machine's halves, that's an inversion -> gate fail
    signal surfaced via :func:`has_good_bad_inversion`.
    """
    human = list(human_ranking)
    machine = list(machine_ranking)
    common = [n for n in human if n in machine]
    if len(common) < 2:
        return 0.0
    pos = {n: i for i, n in enumerate(machine)}
    pairs = 0
    preserved = 0
    for i in range(len(common)):
        for j in range(i + 1, len(common)):
            pairs += 1
            if pos[common[i]] < pos[common[j]]:
                preserved += 1
    return preserved / pairs if pairs else 0.0


def has_good_bad_inversion(good: Iterable[str], bad: Iterable[str], machine_ranking: Iterable[str]) -> bool:
    machine = list(machine_ranking)
    good_pos = [machine.index(g) for g in good if g in machine]
    bad_pos = [machine.index(b) for b in bad if b in machine]
    if not good_pos or not bad_pos:
        return False
    return max(bad_pos) < min(good_pos)
