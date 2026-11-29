"""Tests for hopper brief schema + lint (Wave 1)."""

import pytest

from forex_bot.hopper.brief_schema import BriefLintError, lint_brief, lint_kill_trigger, parse_brief

VALID = """# Hopper Brief: test-brief

**UUID:** 11111111-2222-3333-4444-555555555555
**Source generator:** G2
**Generated at:** 2026-11-01T18:00:00+00:00
**Kill-date trigger:** trigger: date >= 2027-03-01
**Initial score:** 0.50

## HYPOTHESIS
A mean-reversion edge exists in CHOPPY regimes that trend-gated strategies give back.

## MECHANISM
- CHOPPY price mean-reverts around anchors.
- Trend gates are inactive in CHOPPY.
- Regime-filtered entries capture the reversal.
- Session bounds cap tail risk.

## TIMEFRAME ARBITRAGE
H1 regime classification informs M15 entries.

## EVIDENCE OUTSIDE BACKTEST
- Short-horizon reversal conditional on volatility (2018) — academic citation.
- Internal regime validation reports.

## ALTERNATIVE EXPLANATIONS
- Small sample of CHOPPY windows.
- Cost model overcharges.

## KILL CRITERIA
- Forward-test PF < 1.0 after 30 trades.
- Rolling 60d Sharpe < 0.5 for 2 months.
- Drawdown > 6% in 30d.

## RAW-MATERIAL PROVENANCE
- G2 scan of regime PF table.

## PROPOSED TUNING / VARIANT
- Add hard regime gate to bb_rsi_reversion.

## SUGGESTED OWNER LANE
strategy

## INITIAL CONTAINMENT
Does NOT touch production; quarantined until score >= 0.65 OR human gate.
"""


def test_valid_brief_parses_and_lints():
    brief = lint_brief(VALID, name="ok.md")
    assert brief.source_generator == "G2"
    assert brief.kill_trigger.startswith("trigger:")


def test_missing_section_fails():
    text = VALID.replace("## ALTERNATIVE EXPLANATIONS\n- Small sample of CHOPPY windows.\n- Cost model overcharges.\n", "")
    with pytest.raises(BriefLintError) as e:
        lint_brief(text)
    assert any("ALTERNATIVE EXPLANATIONS" in err for err in e.value.errors)


def test_prose_kill_date_fails():
    text = VALID.replace("trigger: date >= 2027-03-01", "next write or when applicable")
    with pytest.raises(BriefLintError) as e:
        lint_brief(text)
    assert any("trigger" in err for err in e.value.errors)


def test_containment_must_declare_no_production():
    text = VALID.replace("Does NOT touch production", "May touch production later")
    with pytest.raises(BriefLintError):
        lint_brief(text)


def test_invalid_generator_rejected():
    text = VALID.replace("**Source generator:** G2", "**Source generator:** G9")
    with pytest.raises(BriefLintError):
        parse_brief(text)


def test_score_out_of_range_rejected():
    text = VALID.replace("**Initial score:** 0.50", "**Initial score:** 1.50")
    with pytest.raises(BriefLintError):
        parse_brief(text)


@pytest.mark.parametrize(
    "trigger,ok",
    [
        ("trigger: date >= 2027-01-01", True),
        ("trigger: forward_test_trade_count >= 50", True),
        ("trigger: regime_distribution.trending >= 0.60 OR date >= 2025-12-31", True),
        ("trigger: hopper_score_below(0.40, count=2) OR date >= 2026-12-31", True),
        ("when the market shifts against us", False),
        ("trigger: ", False),
        ("trigger: review soon please!", False),
    ],
)
def test_kill_trigger_grammar(trigger, ok):
    errors = lint_kill_trigger(trigger)
    assert (not errors) == ok
