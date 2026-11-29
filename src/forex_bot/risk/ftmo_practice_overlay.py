"""FTMO-PRACTICE strict-rule overlay — pure decision logic over injected state.

Card 8a6bfa72 (sprint 2026-11-26-ava-ftmo-dreaming P4-C2, MOCK-ONLY).

The FTMO-PRACTICE $10K account is used SOLELY as a practice run at beating
FTMO qualifications: rules are enforced AS IF the account were a real FTMO
account.  This module is the strict-rule overlay that keeps practice fills
inside the FTMO risk contract (daily-loss halt, total-DD halt, per-trade
risk clamp, concurrency cap, minimum risk:reward refusal, best-day cap
with the preventive halt band).

STRUCTURAL RULES (mock-only re-scope, card 8a6bfa72):

* Pure decision logic over INJECTED account state — no broker, no network
  client, no I/O of any kind.  Same functional shape as
  :class:`risk.engine.GuardrailEngine` (compose-with precedent; the
  engine, ``ftmo_params``, ``guardrail_yaml`` and the AME kill switch are
  read-only inputs and are never modified by this module).
* EVERY FTMO rule number is imported from :mod:`risk.ftmo_params`
  (single source of truth).  This module contains zero numeric FTMO
  literals; the identity (not mere equality) of the re-exported overlay
  constants with the ``ftmo_params`` objects is asserted in
  ``tests/unit/risk/test_ftmo_practice_overlay.py``.
* Risk-budget precedence (card 455dac59, ``GATE_RISK_BUDGET``): for a
  budget-enabled practice account the global concurrent risk-budget gate
  SUPERSEDES the trades/day cap — the overlay refuses orders on budget
  breach and does NOT enforce a trades/day counter in that state.  This
  mirrors the merged precedence on the live risk path.

Semantics notes:

* Daily-loss halt fires at ``>=`` the locked limit (breach at the
  boundary counts — strict practice semantics; the simulated breach-day
  test asserts the boundary halts).
* Total-DD halt compares equity against the starting balance per the
  locked FTMO parameters module.
* Best-day rule: ratio = best positive-day profit / sum of positive-day
  profits.  ``>=`` the enforce threshold halts trading as a preventive
  buffer; ``>=`` the cap threshold is additionally reported as the
  never-crossable FTMO bound.  Zero positive days is a defined no-cap
  state (``best_day_ratio`` is ``None``) — never a division by an empty
  sum.
* A breach-day (daily-loss-limit hit) is computed by
  :func:`is_breach_day`; breach-day counting feeds the promotion-rule
  admission gate in :mod:`risk.ftmo_admission`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

# ─────────────────────────────────────────────────────────────────────────────
# LOCKED FTMO constants — imported, never re-stated (single source of truth)
# ─────────────────────────────────────────────────────────────────────────────

from risk.ftmo_params import (
    FTMO_BEST_DAY_CAP_PCT,
    FTMO_BEST_DAY_ENFORCE_PCT,
    FTMO_DAILY_DD_LIMIT_PCT,
    FTMO_MAX_CONCURRENT_POSITIONS,
    FTMO_MAX_TRADES_PER_DAY,
    FTMO_MIN_RISK_REWARD,
    FTMO_REFERENCE_ACCOUNT_SIZE,
    FTMO_RISK_PER_TRADE_PCT,
    FTMO_TOTAL_DD_LIMIT_PCT,
)

__all__ = [
    # Re-exported LOCKED constants (identity-asserted against ftmo_params)
    "FTMO_BEST_DAY_CAP_PCT",
    "FTMO_BEST_DAY_ENFORCE_PCT",
    "FTMO_DAILY_DD_LIMIT_PCT",
    "FTMO_MAX_CONCURRENT_POSITIONS",
    "FTMO_MAX_TRADES_PER_DAY",
    "FTMO_MIN_RISK_REWARD",
    "FTMO_REFERENCE_ACCOUNT_SIZE",
    "FTMO_RISK_PER_TRADE_PCT",
    "FTMO_TOTAL_DD_LIMIT_PCT",
    # Decision codes
    "HALT_DAILY_LOSS",
    "HALT_TOTAL_DD",
    "HALT_BEST_DAY",
    "CAP_BEST_DAY_EXCEEDED",
    "REFUSAL_MAX_CONCURRENT",
    "REFUSAL_TRADES_PER_DAY",
    "REFUSAL_RISK_BUDGET_BREACH",
    "REFUSAL_MIN_RISK_REWARD",
    # Dataclasses + functions
    "PracticeOrderIntent",
    "PracticeAccountState",
    "OverlayRefusal",
    "OverlayVerdict",
    "daily_dd_fraction",
    "total_dd_fraction",
    "best_day_ratio",
    "is_breach_day",
    "account_halts",
    "check_practice_order",
]


# ─────────────────────────────────────────────────────────────────────────────
# Decision codes (stable string codes, surfaced as data — never exceptions)
# ─────────────────────────────────────────────────────────────────────────────

#: Account-level halt: daily loss at/over the locked daily limit.
HALT_DAILY_LOSS = "daily_loss_halt"

#: Account-level halt: total drawdown at/over the locked total limit.
HALT_TOTAL_DD = "total_dd_halt"

#: Account-level preventive halt: best-day ratio at/over the enforce band.
HALT_BEST_DAY = "best_day_halt"

#: Reported never-crossable bound: best-day ratio at/over the FTMO hard cap.
CAP_BEST_DAY_EXCEEDED = "best_day_cap_exceeded"

#: Order refusal: concurrency cap reached.
REFUSAL_MAX_CONCURRENT = "max_concurrent_positions"

#: Order refusal: trades/day cap reached (non-budget accounts only).
REFUSAL_TRADES_PER_DAY = "trades_per_day"

#: Order refusal: risk-budget breached (budget-enabled accounts only).
REFUSAL_RISK_BUDGET_BREACH = "risk_budget_breach"

#: Order refusal: risk:reward below the locked minimum.
REFUSAL_MIN_RISK_REWARD = "min_risk_reward"


# ─────────────────────────────────────────────────────────────────────────────
# Injected state (mock-only: the caller stages account facts, the overlay
# only decides)
# ─────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class PracticeOrderIntent:
    """An order the practice strategy wants to send, pre-trade."""

    symbol: str
    side: str  # "buy" or "sell"
    risk_amount_usd: float  # dollar loss if the stop is hit
    risk_reward_ratio: float  # reward / risk as planned by the strategy

    def __post_init__(self) -> None:
        if not self.symbol:
            raise ValueError("symbol must be non-empty")
        if self.side not in ("buy", "sell"):
            raise ValueError(f"side must be 'buy' or 'sell', got {self.side!r}")
        if self.risk_amount_usd < 0.0:
            raise ValueError(f"risk_amount_usd must be >= 0, got {self.risk_amount_usd}")
        if self.risk_reward_ratio <= 0.0:
            raise ValueError(f"risk_reward_ratio must be > 0, got {self.risk_reward_ratio}")


@dataclass(frozen=True)
class PracticeAccountState:
    """Injected account snapshot the overlay decides over.

    ``daily_pnl_history`` carries signed per-day P&L for the best-day
    rule.  ``budget_enabled`` + ``budget_used_pct`` + ``budget_pct``
    mirror the ``GATE_RISK_BUDGET`` surface (card 455dac59): fractions of
    equity, injected by the caller — the overlay never computes a budget
    number of its own.
    """

    equity: float
    starting_balance: float = FTMO_REFERENCE_ACCOUNT_SIZE
    day_pnl: float = 0.0
    open_positions: int = 0
    trades_today: int = 0
    daily_pnl_history: Sequence[float] = ()
    budget_enabled: bool = False
    budget_used_pct: float | None = None
    budget_pct: float | None = None

    def __post_init__(self) -> None:
        if self.starting_balance <= 0.0:
            raise ValueError(f"starting_balance must be > 0, got {self.starting_balance}")
        if self.equity <= 0.0:
            raise ValueError(f"equity must be > 0, got {self.equity}")
        if self.open_positions < 0:
            raise ValueError(f"open_positions must be >= 0, got {self.open_positions}")
        if self.trades_today < 0:
            raise ValueError(f"trades_today must be >= 0, got {self.trades_today}")
        if self.budget_enabled and (self.budget_pct is None or self.budget_used_pct is None):
            raise ValueError(
                "budget_enabled=True requires both budget_pct and budget_used_pct "
                "(fail-loud: a half-configured budget surface must not silently trade)"
            )


# ─────────────────────────────────────────────────────────────────────────────
# Derived fractions + the best-day ratio
# ─────────────────────────────────────────────────────────────────────────────
def daily_dd_fraction(state: PracticeAccountState) -> float:
    """Current daily drawdown as a fraction of the starting balance."""
    return max(0.0, -state.day_pnl) / state.starting_balance


def total_dd_fraction(state: PracticeAccountState) -> float:
    """Current total drawdown (starting balance -> equity) as a fraction."""
    return max(0.0, state.starting_balance - state.equity) / state.starting_balance


def best_day_ratio(state: PracticeAccountState) -> float | None:
    """Best positive-day profit over the sum of positive-day profits.

    Returns ``None`` when there are zero positive days — the defined
    no-cap state — rather than dividing by an empty sum.
    """
    profits = [pnl for pnl in state.daily_pnl_history if pnl > 0.0]
    if not profits:
        return None
    return max(profits) / sum(profits)


def is_breach_day(day_pnl: float, starting_balance: float) -> bool:
    """A daily-loss-limit hit IS a breach-day (signed promotion rule).

    Fires at ``>=`` the locked daily limit — the boundary itself breaches.
    Feeds breach-day counting for the admission gate
    (:mod:`risk.ftmo_admission`).
    """
    if starting_balance <= 0.0:
        raise ValueError(f"starting_balance must be > 0, got {starting_balance}")
    return max(0.0, -day_pnl) / starting_balance >= FTMO_DAILY_DD_LIMIT_PCT


# ─────────────────────────────────────────────────────────────────────────────
# Account-level halts
# ─────────────────────────────────────────────────────────────────────────────
def account_halts(state: PracticeAccountState) -> tuple[str, ...]:
    """Halt codes active for the injected account state, in check order.

    While any halt is active, no new order is admitted — the overlay
    reports the halt codes (and reasons via :func:`check_practice_order`)
    instead of raising.
    """
    halts: list[str] = []
    if daily_dd_fraction(state) >= FTMO_DAILY_DD_LIMIT_PCT:
        halts.append(HALT_DAILY_LOSS)
    if total_dd_fraction(state) >= FTMO_TOTAL_DD_LIMIT_PCT:
        halts.append(HALT_TOTAL_DD)
    ratio = best_day_ratio(state)
    if ratio is not None:
        if ratio >= FTMO_BEST_DAY_ENFORCE_PCT:
            halts.append(HALT_BEST_DAY)
        if ratio >= FTMO_BEST_DAY_CAP_PCT:
            halts.append(CAP_BEST_DAY_EXCEEDED)
    return tuple(halts)


# ─────────────────────────────────────────────────────────────────────────────
# Verdict types
# ─────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class OverlayRefusal:
    """One refusal reason, as data (code + observed vs required)."""

    code: str
    observed: object
    required: object
    detail: str = ""


@dataclass(frozen=True)
class OverlayVerdict:
    """Outcome of :func:`check_practice_order`."""

    allowed: bool
    halts: tuple[str, ...]
    refusals: tuple[OverlayRefusal, ...]
    adjusted_risk_usd: float | None
    best_day_ratio: float | None
    daily_dd_fraction: float
    total_dd_fraction: float


# ─────────────────────────────────────────────────────────────────────────────
# Core pre-trade check (pure — no state mutation, no I/O)
# ─────────────────────────────────────────────────────────────────────────────
def check_practice_order(
    order: PracticeOrderIntent,
    state: PracticeAccountState,
) -> OverlayVerdict:
    """Strict-rule pre-trade check for the FTMO-PRACTICE account.

    Check order (deterministic): account-level halts first, then —
    budget-enabled accounts — the risk-budget gate (trades/day is NOT
    enforced for them; ``GATE_RISK_BUDGET`` precedence, card 455dac59),
    else the trades/day cap; then the concurrency cap, the minimum
    risk:reward refusal, and finally the per-trade risk clamp (an
    oversized risk is clamped to the cap, not refused).
    """
    halts = account_halts(state)
    ratio = best_day_ratio(state)
    dd_frac = daily_dd_fraction(state)
    tdd_frac = total_dd_fraction(state)

    if halts:
        reasons: list[OverlayRefusal] = []
        for code in halts:
            if code == HALT_DAILY_LOSS:
                reasons.append(
                    OverlayRefusal(code, dd_frac, FTMO_DAILY_DD_LIMIT_PCT,
                                   "daily loss at/over locked daily limit — breach-day halt")
                )
            elif code == HALT_TOTAL_DD:
                reasons.append(
                    OverlayRefusal(code, tdd_frac, FTMO_TOTAL_DD_LIMIT_PCT,
                                   "total drawdown at/over locked total limit")
                )
            elif code == HALT_BEST_DAY:
                reasons.append(
                    OverlayRefusal(code, ratio, FTMO_BEST_DAY_ENFORCE_PCT,
                                   "best-day ratio in the preventive halt band")
                )
            elif code == CAP_BEST_DAY_EXCEEDED:
                reasons.append(
                    OverlayRefusal(code, ratio, FTMO_BEST_DAY_CAP_PCT,
                                   "best-day ratio at/over the never-crossable FTMO bound")
                )
        return OverlayVerdict(
            allowed=False,
            halts=halts,
            refusals=tuple(reasons),
            adjusted_risk_usd=None,
            best_day_ratio=ratio,
            daily_dd_fraction=dd_frac,
            total_dd_fraction=tdd_frac,
        )

    refusals: list[OverlayRefusal] = []

    # Budget gate precedence: budget-enabled accounts are governed by the
    # concurrent risk budget; the trades/day counter is retired for them.
    if state.budget_enabled:
        assert state.budget_pct is not None and state.budget_used_pct is not None  # __post_init__
        if state.budget_used_pct >= state.budget_pct:
            refusals.append(
                OverlayRefusal(
                    REFUSAL_RISK_BUDGET_BREACH,
                    state.budget_used_pct,
                    state.budget_pct,
                    "risk-budget gate (GATE_RISK_BUDGET) breached — supersedes trades/day",
                )
            )
        # NOTE: no trades/day check on this branch — precedence, tested.
    elif state.trades_today >= FTMO_MAX_TRADES_PER_DAY:
        refusals.append(
            OverlayRefusal(
                REFUSAL_TRADES_PER_DAY,
                state.trades_today,
                FTMO_MAX_TRADES_PER_DAY,
                "trades/day cap reached (non-budget account)",
            )
        )

    if state.open_positions >= FTMO_MAX_CONCURRENT_POSITIONS:
        refusals.append(
            OverlayRefusal(
                REFUSAL_MAX_CONCURRENT,
                state.open_positions,
                FTMO_MAX_CONCURRENT_POSITIONS,
                "concurrency cap reached — the next position is refused",
            )
        )

    if order.risk_reward_ratio < FTMO_MIN_RISK_REWARD:
        refusals.append(
            OverlayRefusal(
                REFUSAL_MIN_RISK_REWARD,
                order.risk_reward_ratio,
                FTMO_MIN_RISK_REWARD,
                "risk:reward below the locked minimum",
            )
        )

    if refusals:
        return OverlayVerdict(
            allowed=False,
            halts=halts,
            refusals=tuple(refusals),
            adjusted_risk_usd=None,
            best_day_ratio=ratio,
            daily_dd_fraction=dd_frac,
            total_dd_fraction=tdd_frac,
        )

    # Per-trade risk clamp: oversize is clamped to the cap, not refused.
    risk_cap_usd = state.equity * FTMO_RISK_PER_TRADE_PCT
    adjusted_risk = min(order.risk_amount_usd, risk_cap_usd)

    return OverlayVerdict(
        allowed=True,
        halts=halts,
        refusals=(),
        adjusted_risk_usd=adjusted_risk,
        best_day_ratio=ratio,
        daily_dd_fraction=dd_frac,
        total_dd_fraction=tdd_frac,
    )
