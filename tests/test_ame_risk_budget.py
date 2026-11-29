"""Risk-budget gate tests — card 455dac59 (owner rulings 2026-11-26).

Global concurrent risk budget for risk-budget-enabled accounts (FTMO
practice account-two): a position consumes budget ONLY while AT RISK
(SL beyond entry); close OR SL→entry releases its slice same-tick
(the authority re-reads the detail provider on every check). The budget
is GLOBAL across symbols and REPLACES the trades/day cap for
budget-enabled accounts. Unset budget = byte-inert current behavior;
the research book (account-one) is exempt by config.

AC map:
  AC1 budget admission   — reject over-budget, accept with headroom.
  AC2 release on SL→entry — SL amended to entry frees the slice same tick.
  AC3 global cross-symbol — EURUSD at-risk blocks a XAUUSD entry.
  AC4 inertness           — budget unset = existing behavior (trades/day
                            gate still binds; budget fields inert).
  AC5 account-one exempt  — no budget configured ⇒ no budget gate.

Also pinned: provider-fault fail-closed, ctor fail-loud misconfig,
caps_usage telemetry, broker detail-provider pricing/at-risk math.

SESSION GATE: mock-only, zero network, zero contact with account ACCT_SLOT_A.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

import ame_risk as arisk
import ame_risk_budget_provider as arbp

DAY1 = datetime(2026, 11, 26, 14, 0, tzinfo=timezone.utc)
BUDGET = 0.02


def _pos(position_id, *, symbol="EURUSD", direction="LONG", entry=1.1000,
         sl=1.0950, risk_fraction=0.005, at_risk=True):
    return arisk.OpenPositionRisk(
        position_id=position_id, symbol=symbol, direction=direction,
        entry_price=entry, stop_loss=sl, risk_fraction=risk_fraction,
    )


def _authority(*, budget=BUDGET, positions, fault=None):
    """RiskAuthority with a budget and a canned fixture position book.

    ``fault`` makes the detail provider raise (fail-closed probe).
    """
    calls = {"n": 0}

    def provider():
        calls["n"] += 1
        if fault is not None:
            raise RuntimeError(f"provider fault: {fault}")
        return list(positions)

    ra = arisk.RiskAuthority(
        initial_balance=10_000.0,
        now=DAY1,
        risk_budget_pct=budget,
        open_positions_detail_provider=provider,
    )
    ra._provider_calls = calls
    return ra


def _check(ra, *, symbol, risk_fraction=0.005, strategy="slot-a"):
    return ra.check(
        strategy_id=strategy, symbol=symbol, tf=5, risk_fraction=risk_fraction,
        now=DAY1,
    )


# ── AC1: budget admission ────────────────────────────────────────────────────


def test_ac1_entry_rejected_when_it_would_exceed_budget():
    """4 at-risk positions at 0.5% each: budget 2% is FULL — a new entry
    (even at the per-trade cap 0.5%) must be rejected on the budget gate.
    """
    book = [_pos(f"p{i}") for i in range(4)]  # 4 × 0.005 = 0.020 = budget
    ra = _authority(positions=book)
    decision = _check(ra, symbol="GBPUSD")
    assert not decision.allowed
    assert decision.gate == arisk.GATE_RISK_BUDGET
    assert "budget" in decision.reason


def test_ac1_entry_accepted_with_headroom():
    """Same book with one position risk-free (SL→entry): 1.5% at-risk —
    a 0.5% entry fits with headroom and is accepted.
    """
    book = [_pos(f"p{i}") for i in range(3)]
    book.append(_pos("p_breakeven", sl=1.1000, risk_fraction=0.005, at_risk=False))
    ra = _authority(positions=book)
    decision = _check(ra, symbol="GBPUSD")
    assert decision.allowed, decision.reason


def test_ac1_boundary_exact_budget_fits():
    """At-risk 1.5% + new 0.5% == 2.0% budget: boundary FITS (<=, not <)."""
    book = [_pos("p0", risk_fraction=0.0075), _pos("p1", risk_fraction=0.0075)]
    ra = _authority(positions=book)
    assert _check(ra, symbol="XAUUSD", risk_fraction=0.005).allowed


# ── AC2: release on SL→entry, same tick ──────────────────────────────────────


def test_ac2_sl_amended_to_entry_releases_budget_immediately():
    """4 saturated at-risk positions reject; the SAME tick the ladder moves
    one position's SL to entry (risk-free), a new entry is accepted — the
    release is immediate because the gate re-reads the provider per check.
    """
    book = [_pos(f"p{i}") for i in range(4)]
    ra = _authority(positions=book)
    assert not _check(ra, symbol="GBPUSD").allowed

    # Ladder L2 +0.5R rung / tier-1 profit: SL → entry on p0.
    book[0] = _pos("p0", sl=1.1000, at_risk=False)
    decision = _check(ra, symbol="GBPUSD")
    assert decision.allowed, decision.reason
    assert ra._provider_calls["n"] == 2  # re-read per check — no cached slots


def test_ac2_terminal_close_releases_budget_immediately():
    """Close-row seam: removing the position from the broker book releases
    its slice on the next admission check.
    """
    book = [_pos(f"p{i}") for i in range(4)]
    ra = _authority(positions=book)
    assert not _check(ra, symbol="GBPUSD").allowed
    book.pop()  # terminal close
    assert _check(ra, symbol="GBPUSD").allowed


# ── AC3: global across symbols ───────────────────────────────────────────────


def test_ac3_eurusd_atrisk_positions_block_xauusd_entry():
    """The budget is account-global: 4 at-risk EURUSD positions block a
    XAUUSD (any-symbol) entry.
    """
    book = [_pos(f"eur{i}") for i in range(4)]  # all EURUSD
    ra = _authority(positions=book)
    decision = _check(ra, symbol="XAUUSD")
    assert not decision.allowed
    assert decision.gate == arisk.GATE_RISK_BUDGET
    assert "XAUUSD" in decision.reason  # rejected entry is named


# ── AC4: inertness — budget unset = current behavior ─────────────────────────


def test_ac4_budget_unset_keeps_trades_per_day_gate():
    """Without a budget the trades/day cap still binds byte-identically:
    4 trades today → the 5th check rejects on trades_per_day, NOT budget.
    """
    ra = arisk.RiskAuthority(initial_balance=10_000.0, now=DAY1)
    for _ in range(4):
        assert _check(ra, symbol="EURUSD").allowed
        ra.record_trade(strategy_id="slot-a", now=DAY1)
    decision = _check(ra, symbol="EURUSD")
    assert not decision.allowed
    assert decision.gate == arisk.GATE_TRADES_PER_DAY


def test_ac4_budget_unset_telemetry_inert():
    """caps_usage carries budget fields as None when no budget configured."""
    ra = arisk.RiskAuthority(initial_balance=10_000.0, now=DAY1)
    usage = ra.caps_usage(now=DAY1)
    assert usage["risk_budget_pct"] is None
    assert usage["risk_budget_used"] is None


def test_ac4_budget_enabled_replaces_trades_per_day_cap():
    """With a budget, the trades/day cap is RETIRED (owner S6 ruling): far
    more than 4 trades/day pass while budget headroom exists.
    """
    ra = _authority(positions=[_pos("p0", risk_fraction=0.002)])
    for i in range(10):
        decision = _check(ra, symbol="EURUSD", strategy=f"slot-{i}")
        assert decision.allowed, f"trade {i + 1}: {decision.reason}"
        ra.record_trade(strategy_id=f"slot-{i}", now=DAY1)


def test_ctor_budget_without_detail_provider_fails_loud():
    """Fail-loud misconfig: a budget cannot boot without the detail seam."""
    with pytest.raises(ValueError, match="detail_provider"):
        arisk.RiskAuthority(
            initial_balance=10_000.0, risk_budget_pct=BUDGET, now=DAY1,
        )


def test_ctor_budget_out_of_range_fails_loud():
    for bad in (0.0, -0.02, 1.5):
        with pytest.raises(ValueError, match="risk_budget_pct"):
            arisk.RiskAuthority(
                initial_balance=10_000.0, risk_budget_pct=bad, now=DAY1,
                open_positions_detail_provider=lambda: [],
            )


def test_provider_fault_fails_closed():
    """A detail-provider fault must never open a position: fail CLOSED."""
    ra = _authority(positions=[], fault="broker socket down")
    decision = _check(ra, symbol="EURUSD")
    assert not decision.allowed
    assert decision.gate == arisk.GATE_RISK_BUDGET
    assert "fail-closed" in decision.reason


def test_telemetry_reports_budget_usage():
    book = [_pos("p0", risk_fraction=0.0075), _pos("p1", risk_fraction=0.005)]
    ra = _authority(positions=book)
    usage = ra.caps_usage(now=DAY1)
    assert usage["risk_budget_pct"] == pytest.approx(BUDGET)
    assert usage["risk_budget_used"] == pytest.approx(0.0125)


# ── AC5: research book exempt by config ──────────────────────────────────────


def test_ac5_account_one_exempt_no_budget_no_gate():
    """Account-one (research book) runs with NO budget configured: even a
    wildly over-budget at-risk book never trips a budget gate — there is
    NO budget gate to trip (config exemption, not a gate bypass).
    """
    book = [_pos(f"p{i}", risk_fraction=0.05) for i in range(10)]  # 50% at-risk
    ra = arisk.RiskAuthority(
        initial_balance=10_000.0, now=DAY1,  # NO risk_budget_pct — exemption
        open_positions_detail_provider=lambda: list(book),
    )
    decision = _check(ra, symbol="XAUUSD")
    assert decision.allowed, decision.reason
    assert decision.gate is None


# ── OpenPositionRisk at-risk rule ────────────────────────────────────────────


def test_at_risk_predicate_matches_owner_definition():
    assert _pos("l", direction="LONG", entry=2000.0, sl=1990.0).is_at_risk
    assert not _pos("lf", direction="LONG", entry=2000.0, sl=2000.0).is_at_risk
    assert not _pos("lp", direction="LONG", entry=2000.0, sl=2010.0).is_at_risk
    assert _pos("s", direction="SHORT", entry=2000.0, sl=2010.0).is_at_risk
    assert not _pos("sf", direction="SHORT", entry=2000.0, sl=2000.0).is_at_risk
    assert not _pos("sp", direction="SHORT", entry=2000.0, sl=1990.0).is_at_risk
    # Unknown direction: conservative AT RISK.
    assert _pos("u", direction="").is_at_risk


# ── broker detail provider (pricing + fail-closed math) ──────────────────────


def test_provider_prices_usd_quoted_position():
    """0.5 lot EURUSD, entry 1.1000 SL 1.0950 → $250 risk; $10k equity →
    2.5% of equity (the classic 50-pip × 50k-units × $10/pip math).
    """
    row = {"position_id": "1", "symbol": "EURUSD", "side": "BUY",
           "volume_lots": 0.5, "entry_price": 1.1000, "sl": 1.0950}
    assert arbp.position_risk_fraction(row, 10_000.0) == pytest.approx(0.025)


def test_provider_converts_usd_base_pair():
    """0.1 lot USDJPY, entry 150.00 SL 149.50 → 50 pips × 10k units =
    ¥5,000 → $33.33 at 150.00 → 0.333% of $10k.
    """
    row = {"position_id": "2", "symbol": "USDJPY", "side": "SELL",
           "volume_lots": 0.1, "entry_price": 150.00, "sl": 150.50}
    assert arbp.position_risk_fraction(row, 10_000.0) == pytest.approx(0.003333, rel=1e-3)


def test_provider_prices_metals_with_ground_truth_lot_size():
    """XAUUSD 1 lot = 100 oz (card 0b27abc1): entry 2400 SL 2390 →
    $1,000 → 1% of $100k.
    """
    row = {"position_id": "3", "symbol": "XAUUSD", "side": "BUY",
           "volume_lots": 1.0, "entry_price": 2400.0, "sl": 2390.0}
    assert arbp.position_risk_fraction(row, 100_000.0) == pytest.approx(0.01)


def test_provider_no_stop_loss_is_full_equity_risk():
    row = {"position_id": "4", "symbol": "EURUSD", "side": "BUY",
           "volume_lots": 0.1, "entry_price": 1.1000, "sl": None}
    assert arbp.position_risk_fraction(row, 10_000.0) == 1.0


def test_provider_unknown_symbol_fails_loud():
    row = {"position_id": "5", "symbol": "AUDNZDM", "side": "BUY",
           "volume_lots": 1.0, "entry_price": 1.1000, "sl": 1.0950}
    with pytest.raises(ValueError, match="lot-size ground truth"):
        arbp.position_risk_fraction(row, 10_000.0)


class _FakeBroker:
    def __init__(self, positions, balance):
        self._positions = positions
        self._balance = balance

    def positions(self):
        return {"count": len(self._positions), "positions": self._positions}

    def account(self):
        return {"account_id": 999, "balance": self._balance}


def test_broker_provider_maps_rows_and_at_risk():
    broker = _FakeBroker(
        [
            {"position_id": "1", "symbol": "EURUSD", "side": "BUY",
             "volume_lots": 0.2, "entry_price": 1.1000, "sl": 1.0950},
            {"position_id": "2", "symbol": "XAUUSD", "side": "SELL",
             "volume_lots": 0.5, "entry_price": 2400.0, "sl": 2400.0},
            {"position_id": "3", "symbol": "GBPUSD", "side": "BUY",
             "volume_lots": 0.1, "entry_price": 1.2700, "sl": None},
        ],
        50_000.0,
    )
    provider = arbp.broker_positions_detail_provider(broker, account_id=999)
    rows = list(provider())
    assert len(rows) == 3
    # p1: $100 risk → 0.2% at-risk; p2: SL at entry → risk-free;
    # p3: no SL → forced at-risk at full equity.
    assert rows[0].risk_fraction == pytest.approx(0.002)
    assert rows[0].is_at_risk
    assert not rows[1].is_at_risk
    assert rows[2].is_at_risk
    assert rows[2].risk_fraction == 1.0


def test_broker_provider_faults_propagate_fail_closed():
    class _Down:
        def positions(self):
            raise ConnectionError("broker socket refused")

    provider = arbp.broker_positions_detail_provider(_Down())
    with pytest.raises(ConnectionError):
        provider()


def test_broker_provider_no_equity_fails_closed():
    broker = _FakeBroker([], None)
    provider = arbp.broker_positions_detail_provider(broker)
    with pytest.raises(ValueError, match="fail closed"):
        provider()
