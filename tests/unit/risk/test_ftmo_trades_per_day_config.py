"""Trades/day budget-era config reconciliation — card 713f0ec2.

The three FTMO trades/day surfaces must agree on ONE canonical value,
4/day (spec R1, profile §3.5 B4 — data/reports/ftmo-safeguard-profile-
2026-11-26.md):

  1. ``src/forex_bot/risk/ftmo_params.py``  ``FTMO_MAX_TRADES_PER_DAY``
  2. ``src/forex_bot/config/strategies.yaml``  ``ftmo.max_trades_per_day``
  3. ``config/paper_ftmo_1step.yaml``  ``risk.max_trades_per_day``

Budget-era precedence (card 455dac59, merged): when an account is
risk-budget-enabled (``risk_budget_pct`` configured), the global
concurrent risk-budget gate (``ame_risk`` ``GATE_RISK_BUDGET``) is the
admission constraint and the trades/day cap is RETIRED — it is not the
binding constraint.  The tests below cite that exact gate semantics.

Direct consumer consistency (card AC3): the ctrader ``RiskGuard``
profile/config defaults import ``FTMO_MAX_TRADES_PER_DAY`` (single
source of truth), so they follow the canonical without private copies.

SESSION GATE: mock-only, zero network, zero live-account contact.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

import ame_risk as arisk
from adapters.ctrader.risk_guard import FTMO_PROFILE_CHALLENGE, FTMOConfig, FTMOProfile
from risk import ftmo_params

#: Card 713f0ec2 canonical (spec R1, profile §3.5 B4).
CANONICAL_TRADES_PER_DAY = 4

REPO_ROOT = Path(__file__).resolve().parents[3]
STRATEGIES_YAML = REPO_ROOT / "src" / "forex_bot" / "config" / "strategies.yaml"
PAPER_1STEP_YAML = REPO_ROOT / "config" / "paper_ftmo_1step.yaml"

DAY1 = datetime(2026, 11, 26, 14, 0, tzinfo=timezone.utc)


# ── AC1: the three named surfaces agree ─────────────────────────────────────


def test_three_surfaces_agree_on_canonical_4():
    """Constant + strategies.yaml ftmo block + paper_ftmo_1step.yaml all
    carry the same canonical 4/day.
    """
    strategies = yaml.safe_load(STRATEGIES_YAML.read_text())
    paper = yaml.safe_load(PAPER_1STEP_YAML.read_text())

    assert ftmo_params.FTMO_MAX_TRADES_PER_DAY == CANONICAL_TRADES_PER_DAY
    assert strategies["forward_test"]["ftmo"]["max_trades_per_day"] == CANONICAL_TRADES_PER_DAY
    assert paper["risk"]["max_trades_per_day"] == CANONICAL_TRADES_PER_DAY


def test_ame_armed_cap_matches_canonical():
    """The armed AME global cap (all slots combined) is already spec R1 —
    reconciliation keeps the whole FTMO family on one number.
    """
    assert arisk.MAX_TRADES_PER_DAY == CANONICAL_TRADES_PER_DAY


# ── AC2: budget-era precedence — budget supersedes trades/day ───────────────


def _detail_provider(positions):
    """Canned open-positions detail provider (card 455dac59 shape)."""
    calls = {"n": 0}

    def provider():
        calls["n"] += 1
        return list(positions)

    provider.calls = calls
    return provider


def _authority(*, budget=None, positions=()):
    return arisk.RiskAuthority(
        initial_balance=10_000.0,
        now=DAY1,
        risk_budget_pct=budget,
        open_positions_detail_provider=_detail_provider(positions) if budget is not None else None,
    )


def _burn_trades(ra, n):
    """Record ``n`` trades today so the trades/day gate *would* bind."""
    for _ in range(n):
        ra.check(strategy_id="slot-a", symbol="EURUSD", tf=5,
                 risk_fraction=0.004, now=DAY1)
        ra.record_trade(strategy_id="slot-a", now=DAY1)


def test_budget_enabled_account_not_bound_by_trades_per_day():
    """risk_budget_pct set + trades_today AT the 4/day cap + budget
    headroom ⇒ entry is ALLOWED — trades/day is retired as the binding
    constraint for budget-enabled accounts (ame_risk check order:
    budget branch pre-empts GATE_TRADES_PER_DAY, card 455dac59).
    """
    ra = _authority(budget=0.02)
    _burn_trades(ra, CANONICAL_TRADES_PER_DAY)
    assert ra._trades_today == CANONICAL_TRADES_PER_DAY  # cap reached…

    decision = ra.check(strategy_id="slot-a", symbol="EURUSD", tf=5,
                        risk_fraction=0.005, now=DAY1)
    assert decision.allowed                      # …yet admitted: budget has headroom
    assert decision.gate != arisk.GATE_TRADES_PER_DAY


def test_budget_disabled_control_trades_per_day_binds():
    """Control: the SAME state without a configured budget still rejects
    on GATE_TRADES_PER_DAY — proving the budget, not a laxer count, is
    what retires the cap above (byte-inert non-budget behavior).
    """
    ra = _authority()  # no risk_budget_pct
    _burn_trades(ra, CANONICAL_TRADES_PER_DAY)

    decision = ra.check(strategy_id="slot-a", symbol="EURUSD", tf=5,
                        risk_fraction=0.005, now=DAY1)
    assert not decision.allowed
    assert decision.gate == arisk.GATE_TRADES_PER_DAY


def test_budget_full_rejects_on_budget_gate_not_trades_day():
    """When the budget IS the binding constraint, attribution is
    GATE_RISK_BUDGET (global concurrent), never trades/day: 4 at-risk
    positions at 0.5% each fill the 2% budget exactly.
    """
    book = [
        arisk.OpenPositionRisk(
            position_id=f"p{i}", symbol="EURUSD", direction="LONG",
            entry_price=1.1000, stop_loss=1.0950, risk_fraction=0.005,
        )
        for i in range(4)
    ]
    ra = _authority(budget=0.02, positions=book)

    decision = ra.check(strategy_id="slot-a", symbol="EURUSD", tf=5,
                        risk_fraction=0.005, now=DAY1)
    assert not decision.allowed
    assert decision.gate == arisk.GATE_RISK_BUDGET
    assert "budget" in decision.reason


# ── AC3: direct consumer follows the canonical ──────────────────────────────


def test_ctrader_risk_guard_defaults_follow_canonical():
    """RiskGuard's FTMOProfile/FTMOConfig defaults import the canonical
    constant — no private copies to drift (card 26eac23a lesson).
    """
    assert FTMO_PROFILE_CHALLENGE.max_trades_per_day == CANONICAL_TRADES_PER_DAY
    assert FTMO_PROFILE_CHALLENGE.max_trades_per_day == ftmo_params.FTMO_MAX_TRADES_PER_DAY
    assert FTMOConfig().max_trades_per_day == CANONICAL_TRADES_PER_DAY
    assert FTMOProfile().max_trades_per_day == CANONICAL_TRADES_PER_DAY


def test_canonical_profile_no_worst_case_warning():
    """4/day × 0.5% = 2.0% worst-case < 3% daily DD ⇒ the default profile
    constructs WITHOUT the worst-case UserWarning (the old 10/day default
    warned by design: 5% > 3%).
    """
    with pytest.warns(UserWarning, match="exceeds daily_loss_limit_pct"):
        FTMOProfile(risk_per_trade_pct=0.005, max_trades_per_day=10)  # old default warns

    import warnings as _w

    with _w.catch_warnings():
        _w.simplefilter("error")  # any warning fails
        FTMOProfile()  # canonical default: silent
