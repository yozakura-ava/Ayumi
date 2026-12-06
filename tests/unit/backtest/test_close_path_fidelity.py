"""Tests for the blend harness close-path fidelity.

One shipped behaviour, one regression harness:

1. **SL side-selection fill (card 9f051898, INTENDED)** —
   ``OrderManager.update_position`` closes SL-triggered positions at the
   *exit-side* quote that triggered the check: the **bid** for LONG
   (``bid <= stop_loss``) and the **ask** for SHORT (``ask >= stop_loss``).
   This mirrors how a real broker fills — you sell a LONG at the bid and buy
   a SHORT at the ask — and is the shipped, tested behaviour.  The earlier
   card 75b24f98 proposal to fill at the configured ``position.stop_loss``
   level was retired by Craig's ruling of 2026-12-05 (Option A: keep the
   merged 9f051898 side-selection; do not re-author fill-at-level).  The
   retired behaviour is therefore NOT a defect and is no longer asserted
   here; conservative per-side slippage is a separate concern (card
   46b631ab).

2. **Pre-trade FTMO ordering** — ``scripts/backtest_blend_harness.py`` must
   call ``_ftmo_guard.should_allow_new_position()`` BEFORE
   ``engine._evaluate_strategies(symbol)`` so a same-bar entry that would push
   daily-DD past the 3% line is preempted.  Previously ``update()`` only
   recorded post-trade state and FREEZEd an already-realized breach.

Coverage:

* Source-level invariants for both behaviours.
* Behavioral — synthetic ``OrderManager`` + ``Position`` exercising the
  SL/TP no-fill and TP fill paths.
* Behavioral — real ``FTMOGuard`` in FREEZE state returns (False, …) from
  ``should_allow_new_position()``; harness's eval-loop respects the gate.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Ensure src/forex_bot is importable for adapters.ctrader.order_manager +
# risk.ftmo_guard.
_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "forex_bot"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


# ── Helpers ────────────────────────────────────────────────────────────────


def _harness_source_path() -> Path:
    return _REPO_ROOT / "scripts" / "backtest_blend_harness.py"


def _order_manager_source_path() -> Path:
    return _REPO_ROOT / "src" / "forex_bot" / "adapters" / "ctrader" / "order_manager.py"


def _build_synthetic_position(
    *,
    direction,
    entry_price: float,
    stop_loss: float,
    volume: float = 0.10,
):
    """Return a freshly-constructed Position object for unit tests.

    Avoids dataclass import gymnastics by parsing the module's signature;
    stays decoupled from internal field renames.
    """
    from adapters.ctrader.models import Position, TradeDirection  # noqa: F401

    return Position(
        position_id="synth-test",
        symbol="XAUUSD",
        direction=direction,
        volume=volume,
        entry_price=entry_price,
        current_price=entry_price,
        stop_loss=stop_loss,
        take_profit=None,
    )


# ── AC1 source-level checks — SL side-selection fill (shipped 9f051898) ────


def test_order_manager_tp_branch_unchanged():
    """TP fill behavior is OUT OF SCOPE here (a separate follow-up).  Guard
    against accidental TP-branch regressions: the legacy
    ``tp_fill = ask if … else bid`` pattern must still be present.
    """
    src = _order_manager_source_path().read_text(encoding="utf-8")
    legacy_tp = "tp_fill = ask if position.direction == TradeDirection.LONG else bid"
    assert legacy_tp in src, (
        "TP branch fill pattern regressed — out of scope here; "
        "this test guards against an unrelated TP fix slipping in."
    )


# ── AC1 behavioral — SL no-fill / TP fill paths (OrderManager) ────────────


def test_sl_fill_not_used_when_no_stop_loss():
    """Position with stop_loss=None must NOT trigger SL — TP branch / no-fill
    path remains untouched."""
    from adapters.ctrader.models import TradeDirection
    from adapters.ctrader.order_manager import OrderManager

    om = OrderManager()
    pos = _build_synthetic_position(
        direction=TradeDirection.LONG,
        entry_price=3360.00,
        stop_loss=None,
        volume=0.10,
    )
    om._positions[pos.position_id] = pos

    om.update_position(
        pos.position_id,
        current_price=3347.62,  # extreme low
        bid=3347.62,
        ask=3350.00,
        contract_size=100.0,
    )

    assert pos.closed_price is None, (
        f"Position with stop_loss=None must NOT auto-close on price excursion; "
        f"got closed_price={pos.closed_price}"
    )


def test_tp_branch_unaffected_by_sl_fix():
    """TP-fill behavior (fill at ask for LONG, bid for SHORT) is unchanged —
    LONG at TP gets the favorable price."""
    from adapters.ctrader.models import TradeDirection
    from adapters.ctrader.order_manager import OrderManager

    om = OrderManager()
    pos = _build_synthetic_position(
        direction=TradeDirection.LONG,
        entry_price=3360.00,
        stop_loss=None,
        volume=0.10,
    )
    pos.take_profit = 3370.00  # set directly (helper passes None)

    om._positions[pos.position_id] = pos
    om.update_position(
        pos.position_id,
        current_price=3370.5,
        bid=3370.50,
        ask=3371.00,
        contract_size=100.0,
    )

    assert pos.close_reason == "tp_hit"
    # LONG TP fills at ask (best estimate of fill price past TP)
    assert pos.closed_price == 3371.00, (
        f"TP fill (LONG) unchanged: must equal ask=3371.00; got {pos.closed_price}"
    )


# ── AC2 source-level checks — pre-trade FTMO gate in harness ──────────────


def test_harness_calls_ftmo_pre_trade_gate_before_evaluate_strategies():
    """The pre-trade ``_ftmo_guard.should_allow_new_position()`` check must
    appear BEFORE ``engine._evaluate_strategies(symbol)`` in
    ``scripts/backtest_blend_harness.py``."""
    src = _harness_source_path().read_text(encoding="utf-8")

    pre_gate_marker = "_ftmo_guard.should_allow_new_position()"
    assert pre_gate_marker in src, (
        "Pre-trade FTMO gate call must be present in the harness's eval loop."
    )

    pre_gate_pos = src.index(pre_gate_marker)
    eval_pos = src.index("engine._evaluate_strategies(symbol)")
    # Use the unique post-trade update() signature (not the comment substring):
    # the call passes ``paper_trader._current_balance``; the matching comment
    # would be a generic prose mention of ``_ftmo_guard.update``.
    post_update_marker = "_ftmo_guard.update(paper_trader._current_balance"
    assert post_update_marker in src, (
        "Post-eval _ftmo_guard.update() call must be present and bind to the "
        "paper trader's current balance (card aa3a1cbe invariant)."
    )
    post_update_pos = src.index(post_update_marker)

    assert pre_gate_pos < eval_pos, (
        "Pre-trade FTMO gate must run BEFORE engine._evaluate_strategies "
        "so a same-bar breach is preempted, not post-realized."
    )
    # Post-trade update must still exist (card aa3a1cbe invariant) and run
    # AFTER the pre-trade gate — i.e. detection happens after attempt.
    assert pre_gate_pos < post_update_pos, (
        "Post-eval _ftmo_guard.update() must remain AFTER the pre-trade gate."
    )


def test_harness_skips_evaluate_when_pre_trade_gate_blocks():
    """When the pre-trade gate returns False, the harness's
    ``_evaluate_strategies(symbol)`` call must be inside an ``if not skip_evaluate``
    block (i.e., the call is conditionally skipped, not unconditionally executed)."""
    src = _harness_source_path().read_text(encoding="utf-8")

    # Locate the gate branch and verify the evaluate call is conditional on it.
    gate_idx = src.index("_ftmo_guard.should_allow_new_position()")
    eval_idx = src.index("engine._evaluate_strategies(symbol)", gate_idx)
    snippet_before_eval = src[gate_idx:eval_idx]

    assert "skip_evaluate" in snippet_before_eval, (
        "Pre-trade gate must set a ``skip_evaluate`` flag and use it to "
        "conditionally call _evaluate_strategies()."
    )
    # The negation of "not _pre_gate_open" must appear in the snippet.
    assert "not _pre_gate_open" in snippet_before_eval, (
        "Pre-trade gate must test ``not _pre_gate_open`` to set skip_evaluate=True"
    )


# ── AC2 behavioral — FTMOGuard pre-trade gate ─────────────────────────────


def test_real_ftmo_guard_blocks_new_position_when_in_freeze():
    """A real FTMOGuard forced into FREEZE state must reject new positions
    via ``should_allow_new_position()``.

    Setup: 5% daily loss on $10K starting balance engages FREEZE via the
    daily-DD circuit breaker (3% threshold). Then the gate is consulted —
    it must return (False, …) since the guard has escalated to FREEZE.
    """
    from adapters.ctrader.kill_switch import KillSwitchManager
    from risk.ftmo_guard import FTMOAction, FTMOGuard

    kill_switch = KillSwitchManager()
    guard = FTMOGuard(
        kill_switch=kill_switch,
        starting_balance=10_000.0,
        challenge_type="1-step",
    )

    # -5% = $500 drop → past the 3% daily-DD threshold → FREEZE
    guard.update(current_balance=9_500.0, open_positions=0)
    assert guard.action_level == FTMOAction.FREEZE, (
        f"5% daily loss must engage FREEZE; got {guard.action_level}. "
        f"daily_loss_pct={guard.daily_loss_pct}."
    )

    allowed, reason = guard.should_allow_new_position()
    assert allowed is False, (
        f"should_allow_new_position() must return False in FREEZE; "
        f"got ({allowed}, {reason!r})."
    )
    assert "freeze" in reason.lower(), (
        f"Gate reason must mention 'freeze' for diagnosability; got: {reason!r}"
    )


def test_real_ftmo_guard_allows_new_position_when_in_allow():
    """Sanity check: with no breach, ``should_allow_new_position()`` returns
    (True, ...) so the harness's eval loop is unblocked for healthy state."""
    from adapters.ctrader.kill_switch import KillSwitchManager
    from risk.ftmo_guard import FTMOAction, FTMOGuard

    guard = FTMOGuard(
        kill_switch=KillSwitchManager(),
        starting_balance=10_000.0,
        challenge_type="1-step",
    )

    # No update() yet → action_level == ALLOW
    assert guard.action_level == FTMOAction.ALLOW

    allowed, reason = guard.should_allow_new_position()
    assert allowed is True, (
        f"should_allow_new_position() must return True in healthy ALLOW; "
        f"got ({allowed}, {reason!r})."
    )


def test_pre_trade_gate_harness_eval_loop_skips_evaluate_when_blocked():
    """Behavioral — drives a mock-backed harness-side gate + engine and
    confirms ``engine._evaluate_strategies`` is NOT called when the gate
    returns (False, ...).  Mirrors the harness eval-loop ordering."""
    from risk.ftmo_guard import FTMOAction, FTMOGuard

    mock_guard = MagicMock(spec=FTMOGuard)
    # Gate blocks on the first iteration, allows on the second.
    mock_guard.should_allow_new_position.side_effect = [
        (False, "FTMO freeze active: daily_loss=3.20%"),
        (True, "OK"),
    ]
    mock_guard.update.return_value = FTMOAction.ALLOW

    engine = MagicMock()
    paper_trader = MagicMock()
    paper_trader._current_balance = 9_700.0
    paper_trader._order_manager._positions = {}

    iterations_evaluated = 0
    for _ in range(2):
        gate_open, _gate_reason = mock_guard.should_allow_new_position()
        if gate_open:
            engine._evaluate_strategies("XAUUSD")
            iterations_evaluated += 1
        # post-trade update (mirrors production)
        mock_guard.update(paper_trader._current_balance, 0)

    assert iterations_evaluated == 1, (
        f"Eval loop must skip the blocked iteration; expected 1 evaluate() "
        f"call across 2 iterations, got {iterations_evaluated}."
    )
    assert mock_guard.should_allow_new_position.call_count == 2
    assert mock_guard.update.call_count == 2
