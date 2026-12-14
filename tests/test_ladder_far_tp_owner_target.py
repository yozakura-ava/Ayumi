"""Owner-target contract: broker TP and ladder steps follow the picked target."""
import pytest
from forex_bot.adapters.ctrader.ladder import L1_OWNER_CONFIG, LadderState, evaluate_rung


def _state(target_r):
    return LadderState("p", 1.1000, 0.0010, "long", 1.0, 1.0, target_r=target_r)


def test_guard_target_1r_closes_whole_and_never_arms_step_beyond_target():
    """Guard: target cap; 1R is a whole close and 3R is unreachable."""
    order = evaluate_rung(L1_OWNER_CONFIG, _state(1.0), 1.1011, 1.1011)
    assert order is not None
    assert order.volume == 1.0
    assert order.rung_index == 0
    state = _state(1.0)
    state.rungs_fired.add(0)
    assert evaluate_rung(L1_OWNER_CONFIG, state, 1.1041, 1.1041) is None


def test_guard_target_3_5r_arms_both_steps():
    """Guard: target cap does not suppress either L1 rung at 3.5R."""
    state = _state(3.5)
    first = evaluate_rung(L1_OWNER_CONFIG, state, 1.1011, 1.1011)
    assert first is not None and first.rung_index == 0
    state.rungs_fired.add(0)
    second = evaluate_rung(L1_OWNER_CONFIG, state, 1.1031, 1.1031)
    assert second is not None and second.rung_index == 1
    assert second.far_tp == pytest.approx(1.1035)
