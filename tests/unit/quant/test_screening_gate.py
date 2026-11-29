"""Tests for quant.screening_gate (card 7dad0e05, spec §10-R3).

Pinned single source of truth: costed + both-halves + >=20 tpm, with the
HARD-FAIL when cost_model_for(symbol) is None (never gross-as-costed;
debt 61f956c5).
"""
from __future__ import annotations

import pytest
from quant.screening_gate import (
    BOTH_HALVES_REQUIRED,
    COSTED_REQUIRED,
    GATE_NAME,
    MIN_TRADES_PER_MONTH,
    GateVerdict,
    ScreeningGateHardFail,
    evaluate,
    require_cost_model,
    split_halves,
    trades_per_month,
)


def trade(pnl: float, costed: bool = True) -> dict:
    return {"pnl": pnl, "cost_modeled": costed}


def winning_trades(n: int = 24) -> list:
    return [trade(1.0) for _ in range(n)]


def test_pinned_constants():
    assert MIN_TRADES_PER_MONTH == 20
    assert COSTED_REQUIRED is True
    assert BOTH_HALVES_REQUIRED is True
    assert GATE_NAME == "ayumi_screening_gate_v1"


class TestHardFail:
    def test_no_cost_model_hard_fails(self):
        with pytest.raises(ScreeningGateHardFail, match="no cost model"):
            require_cost_model("NOSUCHSYMBOL", resolved=None)

    def test_evaluate_hard_fails_before_verdict(self):
        with pytest.raises(ScreeningGateHardFail):
            evaluate(
                symbol="NOSUCHSYMBOL",
                trades=winning_trades(),
                window_start="2025-01-01",
                window_end="2025-06-01",
                cost_model=None,
            )

    def test_resolved_model_passes_through(self):
        assert require_cost_model("XAUUSD", resolved={"spread": 2.0}) == {"spread": 2.0}


class TestEvaluate:
    def test_clean_pass(self):
        verdict = evaluate(
            symbol="XAUUSD",
            trades=winning_trades(96),  # 96 trades over 2 months = 48 tpm
            window_start="2025-01-01",
            window_end="2025-03-01",
            cost_model={"spread": 2.0},
        )
        assert isinstance(verdict, GateVerdict)
        assert verdict.passed is True
        assert verdict.checks["costed"] is True
        assert verdict.checks["trades_per_month"] == 48.0

    def test_gross_never_passes_as_costed(self):
        # debt 61f956c5 / RW-2: gross trades must FAIL the gate even if profitable.
        trades = [trade(1.0, costed=False) for _ in range(96)]
        verdict = evaluate(
            symbol="XAUUSD",
            trades=trades,
            window_start="2025-01-01",
            window_end="2025-03-01",
            cost_model={"spread": 2.0},
        )
        assert verdict.passed is False
        assert any("cost" in r.lower() for r in verdict.reasons)

    def test_no_caller_supplied_costed_flag_exists(self):
        # RW-2: the trust-me `costed` parameter is removed; costing is
        # derived strictly from per-trade cost_modeled markers.
        import inspect

        params = inspect.signature(evaluate).parameters
        assert "costed" not in params
        # Even a caller that tries to smuggle the kwarg cannot pass gross trades.
        with pytest.raises(TypeError):
            evaluate(
                symbol="XAUUSD",
                trades=[trade(1.0, costed=False) for _ in range(96)],
                window_start="2025-01-01",
                window_end="2025-03-01",
                cost_model={"spread": 2.0},
                costed=True,
            )

    def test_both_halves_required(self):
        # First half winning, second half losing: split-stability fails.
        trades = [trade(1.0)] * 24 + [trade(-1.0)] * 24
        verdict = evaluate(
            symbol="XAUUSD",
            trades=trades,
            window_start="2025-01-01",
            window_end="2025-03-01",
            cost_model={"spread": 2.0},
        )
        assert verdict.passed is False
        assert verdict.checks["first_half_positive"] is True
        assert verdict.checks["second_half_positive"] is False

    def test_below_20_tpm_fails(self):
        # 20 trades over 3 months = 6.67 tpm < 20.
        verdict = evaluate(
            symbol="XAUUSD",
            trades=winning_trades(20),
            window_start="2025-01-01",
            window_end="2025-04-01",
            cost_model={"spread": 2.0},
        )
        assert verdict.passed is False
        assert any("below pinned floor" in r for r in verdict.reasons)


class TestHelpers:
    def test_split_halves(self):
        first, second = split_halves([1, 2, 3, 4, 5])
        assert first == [1, 2] and second == [3, 4, 5]

    def test_trades_per_month(self):
        # Jan 1 -> Mar 1 is 2 calendar months (Jan, Feb); 40/2 = 20.0
        assert trades_per_month([{}] * 40, "2025-01-01", "2025-03-01") == 20.0
        assert trades_per_month([], "2025-01-01", "2025-01-15") == 0.0
