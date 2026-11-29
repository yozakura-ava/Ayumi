"""Unit tests for :mod:`risk.ftmo_practice_overlay` — card 8a6bfa72.

Named assertions required by the build checklist:

* Simulated breach-day halt at the daily-loss boundary (the boundary
  itself halts — breach at ``>=`` the locked limit).
* Identity assert: the overlay's re-exported constants ARE the
  ``risk.ftmo_params`` objects (identity, not equality to literals).
* Total-DD halt, per-trade risk clamp, concurrency cap, min-RR boundary,
  best-day halt band + never-crossable cap, zero-positive-days no-cap
  state, and risk-budget precedence (no trades/day counter for
  budget-enabled accounts — card 455dac59).

The overlay is pure decision logic over injected state: every test
stages a :class:`PracticeAccountState` directly.  No broker, no I/O.
"""

from __future__ import annotations

import pytest
from risk import ftmo_params
from risk.ftmo_practice_overlay import (
    CAP_BEST_DAY_EXCEEDED,
    FTMO_BEST_DAY_CAP_PCT,
    FTMO_BEST_DAY_ENFORCE_PCT,
    FTMO_DAILY_DD_LIMIT_PCT,
    FTMO_MAX_CONCURRENT_POSITIONS,
    FTMO_MAX_TRADES_PER_DAY,
    FTMO_MIN_RISK_REWARD,
    FTMO_REFERENCE_ACCOUNT_SIZE,
    FTMO_RISK_PER_TRADE_PCT,
    FTMO_TOTAL_DD_LIMIT_PCT,
    HALT_BEST_DAY,
    HALT_DAILY_LOSS,
    HALT_TOTAL_DD,
    REFUSAL_MAX_CONCURRENT,
    REFUSAL_MIN_RISK_REWARD,
    REFUSAL_RISK_BUDGET_BREACH,
    REFUSAL_TRADES_PER_DAY,
    PracticeAccountState,
    PracticeOrderIntent,
    account_halts,
    best_day_ratio,
    check_practice_order,
    is_breach_day,
)

BASE = FTMO_REFERENCE_ACCOUNT_SIZE


# ─────────────────────────────────────────────────────────────────────────────
# Identity: overlay constants ARE the ftmo_params constants
# ─────────────────────────────────────────────────────────────────────────────
def test_overlay_constants_are_ftmo_params_objects():
    """Identity (``is``), not equality-to-literals: single source of truth."""
    import risk.ftmo_practice_overlay as overlay

    for name in [
        "FTMO_DAILY_DD_LIMIT_PCT",
        "FTMO_TOTAL_DD_LIMIT_PCT",
        "FTMO_REFERENCE_ACCOUNT_SIZE",
        "FTMO_RISK_PER_TRADE_PCT",
        "FTMO_MAX_CONCURRENT_POSITIONS",
        "FTMO_MAX_TRADES_PER_DAY",
        "FTMO_MIN_RISK_REWARD",
        "FTMO_BEST_DAY_CAP_PCT",
        "FTMO_BEST_DAY_ENFORCE_PCT",
    ]:
        assert getattr(overlay, name) is getattr(ftmo_params, name), name


# ─────────────────────────────────────────────────────────────────────────────
# Simulated breach-day halt at the daily-loss boundary
# ─────────────────────────────────────────────────────────────────────────────
def _clean_state(**overrides) -> PracticeAccountState:
    fields = dict(
        equity=BASE,
        starting_balance=BASE,
        day_pnl=0.0,
        open_positions=0,
        trades_today=0,
        daily_pnl_history=(),
    )
    fields.update(overrides)
    return PracticeAccountState(**fields)


def _order(risk_usd=40.0, rr=2.0) -> PracticeOrderIntent:
    return PracticeOrderIntent(
        symbol="EURUSD", side="buy", risk_amount_usd=risk_usd, risk_reward_ratio=rr
    )


def test_simulated_breach_day_halt_at_daily_boundary():
    """A simulated loss exactly AT the daily limit halts (breach at >=)."""
    loss_at_limit = -(BASE * FTMO_DAILY_DD_LIMIT_PCT)  # −$300 on the $10K reference
    state = _clean_state(day_pnl=loss_at_limit)

    assert is_breach_day(loss_at_limit, BASE) is True

    verdict = check_practice_order(_order(), state)
    assert verdict.allowed is False
    assert HALT_DAILY_LOSS in verdict.halts
    assert account_halts(state) == (HALT_DAILY_LOSS,)
    (refusal,) = [r for r in verdict.refusals if r.code == HALT_DAILY_LOSS]
    assert refusal.observed == FTMO_DAILY_DD_LIMIT_PCT  # fraction == locked limit
    assert refusal.required == ftmo_params.FTMO_DAILY_DD_LIMIT_PCT


def test_simulated_breach_day_just_below_boundary_does_not_halt():
    """Strict-but-bounded: a hair under the limit keeps trading."""
    state = _clean_state(day_pnl=-(BASE * FTMO_DAILY_DD_LIMIT_PCT - 0.01))
    assert is_breach_day(state.day_pnl, BASE) is False
    verdict = check_practice_order(_order(), state)
    assert verdict.allowed is True
    assert HALT_DAILY_LOSS not in verdict.halts


def test_simulated_breach_day_beyond_boundary_halts():
    state = _clean_state(day_pnl=-(BASE * FTMO_DAILY_DD_LIMIT_PCT + 0.01))
    assert is_breach_day(state.day_pnl, BASE) is True
    assert check_practice_order(_order(), state).allowed is False


def test_breach_day_zero_pnl_is_not_a_breach():
    assert is_breach_day(0.0, BASE) is False
    assert is_breach_day(25.0, BASE) is False  # a winning day never breaches


# ─────────────────────────────────────────────────────────────────────────────
# Total-DD halt
# ─────────────────────────────────────────────────────────────────────────────
def test_total_dd_halt_at_boundary():
    state = _clean_state(equity=BASE * (1.0 - FTMO_TOTAL_DD_LIMIT_PCT))  # −10% equity
    verdict = check_practice_order(_order(), state)
    assert verdict.allowed is False
    assert HALT_TOTAL_DD in verdict.halts
    assert verdict.total_dd_fraction == FTMO_TOTAL_DD_LIMIT_PCT


def test_total_dd_just_below_boundary_does_not_halt():
    state = _clean_state(equity=BASE * (1.0 - FTMO_TOTAL_DD_LIMIT_PCT) + 1.0)
    assert HALT_TOTAL_DD not in account_halts(state)
    assert check_practice_order(_order(), state).allowed is True


# ─────────────────────────────────────────────────────────────────────────────
# Per-trade risk clamp
# ─────────────────────────────────────────────────────────────────────────────
def test_risk_per_trade_clamped_to_cap():
    state = _clean_state()
    oversize = BASE * FTMO_RISK_PER_TRADE_PCT * 1.2  # 20% over the cap
    verdict = check_practice_order(_order(risk_usd=oversize), state)
    assert verdict.allowed is True
    assert verdict.adjusted_risk_usd == BASE * FTMO_RISK_PER_TRADE_PCT


def test_risk_within_cap_passes_through_untouched():
    state = _clean_state()
    verdict = check_practice_order(_order(risk_usd=40.0), state)
    assert verdict.allowed is True
    assert verdict.adjusted_risk_usd == 40.0


# ─────────────────────────────────────────────────────────────────────────────
# Concurrency cap
# ─────────────────────────────────────────────────────────────────────────────
def test_concurrency_cap_blocks_the_next_position():
    state = _clean_state(open_positions=FTMO_MAX_CONCURRENT_POSITIONS)
    verdict = check_practice_order(_order(), state)
    assert verdict.allowed is False
    (refusal,) = [r for r in verdict.refusals if r.code == REFUSAL_MAX_CONCURRENT]
    assert refusal.observed == FTMO_MAX_CONCURRENT_POSITIONS
    assert refusal.required == ftmo_params.FTMO_MAX_CONCURRENT_POSITIONS


def test_concurrency_just_below_cap_allows():
    state = _clean_state(open_positions=FTMO_MAX_CONCURRENT_POSITIONS - 1)
    assert check_practice_order(_order(), state).allowed is True


# ─────────────────────────────────────────────────────────────────────────────
# Minimum risk:reward boundary
# ─────────────────────────────────────────────────────────────────────────────
def test_min_rr_exactly_at_minimum_passes():
    state = _clean_state()
    verdict = check_practice_order(_order(rr=FTMO_MIN_RISK_REWARD), state)
    assert verdict.allowed is True


def test_min_rr_just_below_minimum_refused_with_data():
    state = _clean_state()
    verdict = check_practice_order(_order(rr=1.49), state)
    assert verdict.allowed is False
    (refusal,) = [r for r in verdict.refusals if r.code == REFUSAL_MIN_RISK_REWARD]
    assert refusal.observed == 1.49
    assert refusal.required == ftmo_params.FTMO_MIN_RISK_REWARD


# ─────────────────────────────────────────────────────────────────────────────
# Trades/day (non-budget accounts) + risk-budget precedence (budget-enabled)
# ─────────────────────────────────────────────────────────────────────────────
def test_trades_per_day_cap_enforced_for_non_budget_accounts():
    state = _clean_state(trades_today=FTMO_MAX_TRADES_PER_DAY)
    verdict = check_practice_order(_order(), state)
    assert verdict.allowed is False
    assert any(r.code == REFUSAL_TRADES_PER_DAY for r in verdict.refusals)

    under_cap = _clean_state(trades_today=FTMO_MAX_TRADES_PER_DAY - 1)
    assert check_practice_order(_order(), under_cap).allowed is True


def test_budget_enabled_state_does_not_enforce_trades_per_day():
    """GATE_RISK_BUDGET supersedes trades/day (card 455dac59) — asserted."""
    state = _clean_state(
        trades_today=FTMO_MAX_TRADES_PER_DAY * 3,  # would breach any trades/day cap
        budget_enabled=True,
        budget_pct=0.02,
        budget_used_pct=0.015,  # within budget
    )
    verdict = check_practice_order(_order(), state)
    assert verdict.allowed is True
    assert all(r.code != REFUSAL_TRADES_PER_DAY for r in verdict.refusals)


def test_budget_enabled_state_refuses_on_budget_breach():
    state = _clean_state(
        trades_today=FTMO_MAX_TRADES_PER_DAY * 3,
        budget_enabled=True,
        budget_pct=0.02,
        budget_used_pct=0.02,  # at the budget — breached
    )
    verdict = check_practice_order(_order(), state)
    assert verdict.allowed is False
    (refusal,) = [r for r in verdict.refusals if r.code == REFUSAL_RISK_BUDGET_BREACH]
    assert refusal.observed == 0.02
    assert refusal.required == 0.02


def test_half_configured_budget_surface_fails_loud():
    with pytest.raises(ValueError):
        _clean_state(budget_enabled=True, budget_pct=0.02)  # used_pct missing


# ─────────────────────────────────────────────────────────────────────────────
# Best-day rule: halt band, never-crossable cap, zero-positive-days state
# ─────────────────────────────────────────────────────────────────────────────
def test_best_day_ratio_at_hard_cap_reports_cap_and_halts():
    state = _clean_state(daily_pnl_history=(300.0, 200.0, 100.0))  # 300/600
    assert best_day_ratio(state) == FTMO_BEST_DAY_CAP_PCT  # exactly at the bound
    halts = account_halts(state)
    assert HALT_BEST_DAY in halts
    assert CAP_BEST_DAY_EXCEEDED in halts
    assert check_practice_order(_order(), state).allowed is False


def test_best_day_ratio_at_enforce_band_halts_without_cap_code():
    state = _clean_state(daily_pnl_history=(200.0, 150.0, 100.0, 50.0))  # 200/500
    assert best_day_ratio(state) == FTMO_BEST_DAY_ENFORCE_PCT
    halts = account_halts(state)
    assert HALT_BEST_DAY in halts
    assert CAP_BEST_DAY_EXCEEDED not in halts


def test_best_day_ratio_below_enforce_band_continues():
    state = _clean_state(daily_pnl_history=(100.0, 78.0, 78.0))  # ≈0.3906
    assert account_halts(state) == ()
    assert check_practice_order(_order(), state).allowed is True


def test_zero_positive_days_is_defined_no_cap_state():
    state = _clean_state(daily_pnl_history=(-50.0, -20.0))
    assert best_day_ratio(state) is None
    assert account_halts(state) == ()
    verdict = check_practice_order(_order(), state)
    assert verdict.allowed is True
    assert verdict.best_day_ratio is None


# ─────────────────────────────────────────────────────────────────────────────
# Halts preempt order-level checks
# ─────────────────────────────────────────────────────────────────────────────
def test_active_halt_blocks_even_a_well_formed_order():
    state = _clean_state(day_pnl=-(BASE * FTMO_DAILY_DD_LIMIT_PCT))
    verdict = check_practice_order(_order(rr=3.0, risk_usd=10.0), state)
    assert verdict.allowed is False
    assert verdict.refusals[0].code == HALT_DAILY_LOSS
    assert verdict.adjusted_risk_usd is None


def test_overlay_is_pure_state_is_not_mutated():
    """Structural mock-only rule: deciding over injected state mutates nothing."""
    state = _clean_state(trades_today=2, open_positions=1)
    _ = check_practice_order(_order(), state)
    assert state.trades_today == 2
    assert state.open_positions == 1
