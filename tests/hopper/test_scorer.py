"""Tests for the six-dim scorer + calibration-mode gate (Wave 1)."""

import pytest

import datetime as dt

from forex_bot.hopper.brief_schema import lint_brief
from forex_bot.hopper.scorer import (
    AUTO_PROMOTE_THRESHOLD,
    HUMAN_GATE_THRESHOLD,
    has_good_bad_inversion,
    rank_agreement,
    score_brief,
    triage_band,
)

from tests.hopper.test_brief_schema import VALID


def test_weights_sum_to_one():
    from forex_bot.hopper.scorer import WEIGHTS

    assert abs(sum(WEIGHTS.values()) - 1.0) < 1e-9


def test_triage_bands():
    assert triage_band(0.70) == "auto_promote"
    assert triage_band(0.50) == "human_gate"
    assert triage_band(0.20) == "rescore_or_kill"


def test_calibration_mode_blocks_auto_promotion():
    brief = lint_brief(VALID)
    result = score_brief(brief, calibration_mode=True)
    assert result.calibration is True
    assert result.promoted is False
    assert result.band != "auto_promote"


def test_calibration_downgrades_would_promote():
    brief = lint_brief(VALID)
    # Force total above the auto threshold via perfect dims on a fresh brief.
    result = score_brief(brief, now=dt.datetime(2026, 11, 2, tzinfo=dt.timezone.utc))
    if result.total >= AUTO_PROMOTE_THRESHOLD:
        assert result.band == "human_gate"
    # And non-calibration mode would promote the same brief.
    live = score_brief(brief, now=dt.datetime(2026, 11, 2, tzinfo=dt.timezone.utc), calibration_mode=False)
    assert live.promoted == (live.total >= AUTO_PROMOTE_THRESHOLD)


def test_freshness_decays():
    brief = lint_brief(VALID)
    fresh = score_brief(brief, now=dt.datetime(2026, 11, 2, tzinfo=dt.timezone.utc))
    stale = score_brief(brief, now=dt.datetime(2027, 3, 1, tzinfo=dt.timezone.utc))
    assert stale.dims["freshness"] < fresh.dims["freshness"]
    assert stale.total < fresh.total


def test_orthogonality_uses_correlation():
    brief = lint_brief(VALID)
    low = score_brief(brief, correlation=0.2)
    high = score_brief(brief, correlation=0.9)
    assert low.dims["orthogonality"] > high.dims["orthogonality"]


def test_rank_agreement_perfect_and_zero():
    human = ["a", "b", "c", "d"]
    assert rank_agreement(human, ["a", "b", "c", "d"]) == 1.0
    assert rank_agreement(human, ["d", "c", "b", "a"]) == 0.0


def test_good_bad_inversion_detection():
    good = ["a", "b"]
    bad = ["c", "d"]
    assert not has_good_bad_inversion(good, bad, ["a", "b", "c", "d"])
    assert has_good_bad_inversion(good, bad, ["c", "d", "a", "b"])


def test_thresholds_match_design():
    assert AUTO_PROMOTE_THRESHOLD == 0.65
    assert HUMAN_GATE_THRESHOLD == 0.40


# --- 2026-11-01 recalibration: evidence substance + verdict penalties ---

from forex_bot.hopper.scorer import verdict_penalty  # noqa: E402

_SUBSTANCE_BODY = """# Hopper Brief: t

**UUID:** u
**Source generator:** G1
**Generated at:** 2026-11-01T00:00:00+00:00
**Kill-date trigger:** trigger: date >= 2099-01-01
**Initial score:** 0.00

## HYPOTHESIS
h

## MECHANISM
- a
- b

## TIMEFRAME ARBITRAGE
t

## EVIDENCE OUTSIDE BACKTEST
- Walk-forward: PF=2.25 over 61 trades, 2/5 windows above breakeven.

## ALTERNATIVE EXPLANATIONS
- x

## KILL CRITERIA
- PF < 1.0 after 30 trades
- Sharpe < 0 rolling 60d
- Kill by date >= 2099-01-01

## RAW-MATERIAL PROVENANCE
- test

## PROPOSED TUNING / VARIANT
- test

## SUGGESTED OWNER LANE
research

## INITIAL CONTAINMENT
Does NOT touch production; quarantined in the hopper.
"""

_PROSE_ONLY_BODY = _SUBSTANCE_BODY.replace(
    "- Walk-forward: PF=2.25 over 61 trades, 2/5 windows above breakeven.",
    "- Andersen et al. (2011) https://example.com doi:10.1 ssrn arXiv (1997) et al. et al. et al. et al. et al. et al. et al.",
)

_ZERO_TRADE_BODY = _SUBSTANCE_BODY.replace(
    "## HYPOTHESIS\nh", "## HYPOTHESIS\nZero trades across all 9 cells."
)


def _brief(body: str):
    return lint_brief(body)


def test_substance_beats_prose_density():
    now = dt.datetime(2026, 11, 2, tzinfo=dt.timezone.utc)
    substantive = score_brief(_brief(_SUBSTANCE_BODY), now=now)
    prose = score_brief(_brief(_PROSE_ONLY_BODY), now=now)
    assert substantive.dims["evidence_diversity"] > prose.dims["evidence_diversity"]
    assert substantive.total > prose.total


def test_zero_trade_penalty_applied():
    now = dt.datetime(2026, 11, 2, tzinfo=dt.timezone.utc)
    clean = score_brief(_brief(_SUBSTANCE_BODY), now=now)
    dead = score_brief(_brief(_ZERO_TRADE_BODY), now=now)
    assert verdict_penalty(_ZERO_TRADE_BODY) == pytest.approx(0.5)
    assert dead.total < clean.total


def test_penalty_floor_and_stack():
    text = "Zero trades. Logical contradiction; marked deprecated."
    assert verdict_penalty(text) == pytest.approx(0.3)  # 0.5*0.6 floored
    assert verdict_penalty("a clean brief") == 1.0


def test_penalties_cannot_reach_auto_promote():
    now = dt.datetime(2026, 11, 2, tzinfo=dt.timezone.utc)
    result = score_brief(_brief(_ZERO_TRADE_BODY), now=now, calibration_mode=False)
    assert result.band != "auto_promote"


# --- card 4bdde205 item 2: numbered-list recognition (G1a AC2 root cause) ---

def test_numbered_enumerations_score_as_list_steps():
    """Edge briefs enumerate causal steps / kill criteria as numbered items
    ("1. ...", "2) ..."); the shipped rubric counted only ``-``/``*``
    bullets, so every Edge brief's enumerations scored as prose. After
    card 4bdde205 the numbered form scores identically to the bullet form."""
    from forex_bot.hopper.scorer import _kill_observability, _mechanism_clarity

    bullet = (
        "## MECHANISM\n"
        "- step one\n"
        "- step two\n"
        "\n"
        "## KILL CRITERIA\n"
        "- PF < 1.0 after 30 trades\n"
        "- Sharpe < 0 rolling 60d\n"
        "- Drawdown > 6% within 30 sessions\n"
    )
    numbered = (
        "## MECHANISM\n"
        "1. step one\n"
        "2) step two\n"
        "\n"
        "## KILL CRITERIA\n"
        "1. PF < 1.0 after 30 trades\n"
        "2. Sharpe < 0 rolling 60d\n"
        "3. Drawdown > 6% within 30 sessions\n"
    )
    assert _mechanism_clarity(bullet) == 1.0
    assert _mechanism_clarity(numbered) == 1.0  # was 0.0 pre-recognition
    assert _kill_observability(bullet) == 1.0
    assert _kill_observability(numbered) == 1.0  # was 0.25 (1 stray bullet) pre-fix


def test_mechanism_numbered_steps_cap_and_wave1_shape():
    """Wave-1 shape: 3-4 numbered steps -> capped 1.0; a single numbered
    step -> 0.5 (same step economics as bullets)."""
    from forex_bot.hopper.scorer import _mechanism_clarity

    wave1 = "## MECHANISM\nThree causal steps:\n\n1. **flows.** x\n2. **order flow.** y\n3. **session structure.** z\n"
    assert _mechanism_clarity(wave1) == 1.0
    assert _mechanism_clarity("## MECHANISM\n1. only step\n") == 0.5
    assert _mechanism_clarity("## MECHANISM\nprose paragraph, no list syntax\n") == 0.0
