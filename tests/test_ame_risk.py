"""AME Slice C risk tests — RiskAuthority + FTMO formula A6 + S4 (card 279bb0e1).

A6 evidence (council R4): FTMO's documented definition below is quoted from
ftmo.com/en/trading-objectives (fetched 2026-11-04). The published worked
examples are reproduced VERBATIM in this file:

- Maximum Daily Loss (1-Step, $100,000 account): "Limit for Day 1:
  Initial Simulated Capital = $100,000; Calculation = $100,000 - $3,000 =
  $97,000". "Limit for Day 2: Balance at midnight CE(S)T between Day 1 and
  Day 2 = $102,000; Calculation = $102,000 - $3,000 = $99,000". "Limit for
  Day 3: Balance at midnight = $101,000; Calculation = $101,000 - $3,000 =
  $98,000".
- Maximum Loss (1-Step, trailing): "Day 1 = $90,000"; Day 2 (midnight
  balance $104,000) = $94,000; Day 3 (midnight $103,000) = $94,000 —
  "Because the closing balance between Day 1 and Day 2 is higher than from
  Day 2 and Day 3, that is the balance used".

Day-boundary divergence (recorded per the golden spec): FTMO recalculates
its limits at 00:00 CE(S)T; the AME engine rolls its internal trading day
at America/Toronto midnight per risk.ftmo_guard (Owner ruling 2026-07-17) —
the golden spec pins "Trading-day boundary per risk.ftmo_guard". Dollar
math is identical; only reset timing diverges; cutover is scheduled at the
FTMO boundary (AME-17) to keep budgets aligned.

SESSION GATE: mock-only, zero network, zero contact with account ACCT_SLOT_A.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

import ame_journal as ajrn
import ame_kill_switch as akill
import ame_risk as arisk
import ame_slots as aslots

#: Day 1 = 2026-11-04 14:00 UTC (Toronto 09:00 EST — mid-day, no roll).
DAY1 = datetime(2026, 11, 4, 14, 0, tzinfo=timezone.utc)
DAY2 = datetime(2026, 11, 5, 14, 0, tzinfo=timezone.utc)
DAY3 = datetime(2026, 11, 6, 14, 0, tzinfo=timezone.utc)


def _slot(slot_id, *, symbol="EURUSD", tf=5, enabled=True, params=None):
    return aslots.SlotConfig(
        slot_id=slot_id, symbol=symbol, timeframe=tf, strategy="demo-qualifier",
        enabled=enabled, warmup_bars=0, hopper_wave_id=None, params=params or {},
    )


def _make(tmp_path=None, *, initial=10_000.0, kill=None, journal=None,
          positions=None, deals=None, slots=None):
    ra = arisk.RiskAuthority(
        initial_balance=initial, kill_switch=kill, journal=journal,
        positions_provider=positions, deals_provider=deals, now=DAY1,
    )
    if slots is not None:
        ra.update_slots(slots)
    return ra


# ---------------------------------------------------------------------------
# Canonical caps (REQ AME-5)
# ---------------------------------------------------------------------------


def test_caps_constants_match_spec():
    """Global caps are the canonical spec numbers (R1): 3%/10%/4/2/0.5%."""
    assert arisk.DAILY_LOSS_CAP == 0.03
    assert arisk.TOTAL_DD_CAP == 0.10
    assert arisk.MAX_TRADES_PER_DAY == 4
    assert arisk.MAX_CONCURRENT_POSITIONS == 2
    assert arisk.RISK_PER_TRADE_CAP == 0.005
    assert akill.LATCH_DAILY_LOSS_FRACTION == 0.027
    assert akill.LATCH_TOTAL_DD_FRACTION == 0.09
    assert akill.LATCH_CONSECUTIVE_REJECTIONS == 5


def test_check_order_kill_switch_first(tmp_path):
    """Check order: kill-switch -> global -> per-strategy -> execute.

    With the switch latched AND the daily cap breached AND the slot cap
    exhausted, the recorded gate is kill_switch — the first gate in order.
    """
    journal = ajrn.JournalBus(tmp_path)
    kill = akill.KillSwitch(tmp_path / "kill_state.json", journal=journal)
    kill.load()
    for _ in range(5):
        kill.note_rejection(now=DAY1)
    ra = _make(
        tmp_path, kill=kill, journal=journal,
        slots=[_slot("a"), _slot("b")],
    )
    ra.update_slots([_slot("a"), _slot("b")])
    ra.update_account_state(equity=9_000.0, balance=9_000.0, now=DAY1)  # -10%
    ra.update_slots([_slot("a"), _slot("b")])

    d = ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                 risk_fraction=0.004, now=DAY1)
    assert d.allowed is False and d.gate == "kill_switch"

    # Unlatch (human clear) -> next gate in order (daily) takes over.
    kill.clear(cleared_by="test", now=DAY1)
    d2 = ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                  risk_fraction=0.004, now=DAY1)
    assert d2.gate == "daily_loss"


def test_check_order_global_before_per_strategy(tmp_path):
    """Daily-cap breach outranks an exhausted per-strategy cap."""
    journal = ajrn.JournalBus(tmp_path)
    ra = _make(tmp_path, journal=journal, slots=[_slot("a"), _slot("b")])
    ra.update_account_state(equity=9_650.0, balance=9_650.0, now=DAY1)  # -3.5%
    d = ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                 risk_fraction=0.004, now=DAY1)
    assert d.gate == "daily_loss"  # NOT per_strategy_trades
    # Fix the equity; the family per-strategy cap now decides.
    ra.update_account_state(equity=9_990.0, balance=9_990.0, now=DAY1)
    assert ra.record_trade and ra.check(
        strategy_id="a", symbol="EURUSD", tf=5, risk_fraction=0.004, now=DAY1
    ).allowed
    ra.record_trade(strategy_id="a", now=DAY1)
    d2 = ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                  risk_fraction=0.004, now=DAY1)
    assert d2.gate == "per_strategy_trades"
    d3 = ra.check(strategy_id="b", symbol="EURUSD", tf=5,
                  risk_fraction=0.004, now=DAY1)
    assert d3.allowed and d3.gate is None


def test_every_rejection_records_which_gate(tmp_path):
    """REQ AME-5: every rejection records WHICH gate rejected (journaled).

    No kill switch wired here — this isolates the GLOBAL daily gate itself
    (with posture A wired, the 2.7% latch preempts the 3% gate; that
    preemption is asserted in the check-order and S4 tests)."""
    journal = ajrn.JournalBus(tmp_path)
    ra = _make(tmp_path, journal=journal, initial=10_000.0)
    ra.update_account_state(equity=9_600.0, balance=9_600.0, now=DAY1)  # -4%
    d = ra.check(strategy_id="solo", symbol="EURUSD", tf=5,
                 risk_fraction=0.004, now=DAY1)
    assert d.allowed is False and d.gate == "daily_loss"
    rejects = journal.read_rows(ajrn.REJECTIONS)
    assert rejects and rejects[-1]["gate"] == "daily_loss"
    for key in ("strategy_id", "symbol", "tf", "ts", "reason"):
        assert rejects[-1].get(key), f"rejection row missing {key}"
    decisions = journal.read_rows(ajrn.DECISIONS)
    assert decisions[-1]["decision"] == "reject"
    assert decisions[-1]["gate"] == "daily_loss"


def test_concurrent_cap_is_broker_derived(tmp_path):
    """AME-5: exposure counts come from the broker registry, fail-closed."""
    ra = _make(positions=lambda: 2, slots=[])
    d = ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                 risk_fraction=0.004, now=DAY1)
    assert d.gate == "max_concurrent"
    ra_ok = _make(positions=lambda: 1)
    assert ra_ok.check(strategy_id="a", symbol="EURUSD", tf=5,
                       risk_fraction=0.004, now=DAY1).allowed
    def _boom():
        raise RuntimeError("broker down")
    ra_fault = _make(positions=_boom)
    assert ra_fault.check(strategy_id="a", symbol="EURUSD", tf=5,
                          risk_fraction=0.004, now=DAY1).gate == "max_concurrent"


def test_per_trade_risk_cap_boundary(tmp_path):
    """0.5% per trade: > cap rejects, == cap passes."""
    ra = _make()
    assert ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                    risk_fraction=0.006, now=DAY1).gate == "risk_per_trade"
    assert ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                    risk_fraction=0.005, now=DAY1).allowed


def test_global_trades_cap_across_all_slots(tmp_path):
    """4 trades/day is GLOBAL — slots combined, never per-slot.

    Family caps are deliberately relaxed via params overrides so the GLOBAL
    cap is the binding gate in this test (family behavior has its own test)."""
    ra = _make(slots=[
        _slot("a", params={"max_trades_per_day": 4}),
        _slot("b", params={"max_trades_per_day": 4}),
    ])
    for sid in ("a", "b", "a", "b"):
        assert ra.check(strategy_id=sid, symbol="EURUSD", tf=5,
                        risk_fraction=0.004, now=DAY1).allowed
        ra.record_trade(strategy_id=sid, now=DAY1)
    d = ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                 risk_fraction=0.004, now=DAY1)
    assert d.gate == "trades_per_day"
    assert "ALL slots combined" in d.reason


# ---------------------------------------------------------------------------
# Family-aware defaults (REQ AME-5, council K8)
# ---------------------------------------------------------------------------


def test_family_aware_default_one_trade_per_slot(tmp_path):
    """Siblings sharing symbol+TF default to max 1 trade/day EACH."""
    ra = _make(slots=[_slot("a"), _slot("b")])
    assert ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                    risk_fraction=0.004, now=DAY1).allowed
    ra.record_trade(strategy_id="a", now=DAY1)
    d = ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                 risk_fraction=0.004, now=DAY1)
    assert d.gate == "per_strategy_trades"
    # Sibling b still has its OWN single trade.
    assert ra.check(strategy_id="b", symbol="EURUSD", tf=5,
                    risk_fraction=0.004, now=DAY1).allowed
    # A sibling on a DIFFERENT symbol is a different family — unaffected.
    ra2 = _make(slots=[_slot("a"), _slot("g", symbol="GBPUSD")])
    assert ra2.check(strategy_id="g", symbol="GBPUSD", tf=5,
                     risk_fraction=0.004, now=DAY1).allowed


def test_family_cap_relaxation_is_deliberate_and_validated(tmp_path):
    """params.max_trades_per_day relaxes the family default; bad values fail loud."""
    ra = _make(slots=[_slot("a"), _slot("b", params={"max_trades_per_day": 2})])
    assert ra.update_slots([_slot("a"), _slot("b", params={"max_trades_per_day": 2})])[
        "b"] == 2
    assert ra.check(strategy_id="b", symbol="EURUSD", tf=5,
                    risk_fraction=0.004, now=DAY1).allowed
    ra.record_trade(strategy_id="b", now=DAY1)
    assert ra.check(strategy_id="b", symbol="EURUSD", tf=5,
                    risk_fraction=0.004, now=DAY1).allowed  # cap 2
    ra.record_trade(strategy_id="b", now=DAY1)
    assert ra.check(strategy_id="b", symbol="EURUSD", tf=5,
                    risk_fraction=0.004, now=DAY1).gate == "per_strategy_trades"
    with pytest.raises(ValueError, match="max_trades_per_day"):
        ra.update_slots([_slot("bad", params={"max_trades_per_day": 0})])
    with pytest.raises(ValueError, match="max_trades_per_day"):
        ra.update_slots([_slot("bad", params={"max_trades_per_day": True})])


# ---------------------------------------------------------------------------
# Day-caps continuity (REQ AME-5, council K2)
# ---------------------------------------------------------------------------


def test_day_caps_seeded_from_deals_restart_never_resets(tmp_path):
    """Boot seeding: today's deals count; a fresh instance stays seeded."""
    deals = [
        {"ts": "2026-11-04T13:00:00+00:00", "pnl": -50.0},
        {"ts": "2026-11-04T13:30:00+00:00", "pnl": -20.0},
        {"ts": "2026-11-04T14:30:00+00:00", "pnl": 30.0},
        {"ts": "2026-11-03T15:00:00+00:00", "pnl": -999.0},  # yesterday
    ]
    ra = _make(deals=deals)
    ra.seed_from_deals(deals, now=DAY1)
    usage = ra.caps_usage(now=DAY1)
    assert usage["trades_used_today"] == 3
    # Today-only realized seed: -50 -20 = 0.7%, NOT yesterday's -999.
    assert usage["metrics"]["daily_loss_pct"] == pytest.approx(0.007)
    # Restart: a brand-new authority re-seeded from the same history.
    ra2 = _make(deals=deals)
    ra2.seed_from_deals(deals, now=DAY1)
    # 3 used today -> the 4th trade is allowed; the 5th is not (the restart
    # never reset the budget — continuity across the new instance).
    d = ra2.check(strategy_id="a", symbol="EURUSD", tf=5,
                  risk_fraction=0.004, now=DAY1)
    assert d.allowed is True and d.gate is None
    ra2.record_trade(strategy_id="a", now=DAY1)
    d2 = ra2.check(strategy_id="a", symbol="EURUSD", tf=5,
                   risk_fraction=0.004, now=DAY1)
    assert d2.gate == "trades_per_day"


def test_seeded_realized_loss_gates_before_equity_seen(tmp_path):
    """Realized-loss seed bounds the daily estimate until equity arrives."""
    deals = [{"ts": "2026-11-04T13:00:00+00:00", "pnl": -350.0}]  # 3.5% of 10k
    ra = _make(deals=deals)
    ra.seed_from_deals(deals, now=DAY1)
    d = ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                 risk_fraction=0.004, now=DAY1)
    assert d.gate == "daily_loss"
    assert d.metrics["basis"] == "seeded-deals"
    # Once live equity arrives, the equity basis supersedes the seed.
    ra.update_account_state(equity=9_950.0, balance=9_950.0, now=DAY1)
    d2 = ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                  risk_fraction=0.004, now=DAY1)
    assert d2.allowed and d2.metrics["basis"] == "equity"


# ---------------------------------------------------------------------------
# S4 — synthetic two-strategy combined loss trips the global cap
# ---------------------------------------------------------------------------


def test_s4_two_strategy_combined_loss_trips_global_cap(tmp_path):
    """S4: two slots' combined loss trips the GLOBAL daily cap — no live
    breach required, pure synthetic equity updates."""
    journal = ajrn.JournalBus(tmp_path)
    kill = akill.KillSwitch(tmp_path / "kill_state.json", journal=journal)
    kill.load()
    ra = _make(tmp_path, kill=kill, journal=journal,
               slots=[_slot("a"), _slot("b")])

    # Slot a loses 2.0%, slot b loses 0.5% — combined -2.5%: under caps.
    ra.update_account_state(equity=9_750.0, balance=9_750.0, now=DAY1)
    assert ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                    risk_fraction=0.004, now=DAY1).allowed
    assert ra.check(strategy_id="b", symbol="EURUSD", tf=5,
                    risk_fraction=0.004, now=DAY1).allowed

    # Combined loss deepens to -4.0%: the GLOBAL daily-cap METRIC trips
    # (0.04 >= 0.03). With posture A wired, the 2.7% latch preempts the 3%
    # gate — the halt is expressed through the kill switch, by design.
    ra.update_account_state(equity=9_600.0, balance=9_600.0, now=DAY1)
    d_a = ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                   risk_fraction=0.004, now=DAY1)
    d_b = ra.check(strategy_id="b", symbol="EURUSD", tf=5,
                   risk_fraction=0.004, now=DAY1)
    assert d_a.metrics["daily_loss_pct"] == pytest.approx(0.04)  # cap trips
    assert kill.latched                       # -4% >= 2.7% latch (posture A)
    assert d_a.gate == "kill_switch"          # first reject names the latch
    assert d_b.gate == "kill_switch"          # both slots halted by one metric

    # The 3% GLOBAL gate itself trips on the SAME combined metrics when the
    # posture-A latch is not wired (proves the cap math S4 asserts).
    ra_nokill = _make(initial=10_000.0)
    ra_nokill.update_account_state(equity=9_600.0, balance=9_600.0, now=DAY1)
    d_global = ra_nokill.check(strategy_id="a", symbol="EURUSD", tf=5,
                               risk_fraction=0.004, now=DAY1)
    assert d_global.gate == "daily_loss"

    decisions = journal.read_rows(ajrn.DECISIONS)
    gated = {row["strategy_id"] for row in decisions if row["decision"] == "reject"}
    assert {"a", "b"} <= gated, "both slots must be gated by the combined loss"


# ---------------------------------------------------------------------------
# A6 — FTMO documented formula (council R4)
# ---------------------------------------------------------------------------


def test_a6_maximum_daily_loss_worked_example(tmp_path):
    """A6: FTMO's published Maximum Daily Loss example, verbatim.

    ftmo.com/en/trading-objectives (fetched 2026-11-04), $100,000 account:
    Day 1 = 100,000 - 3,000 = 97,000; Day 2 (midnight balance 102,000) =
    99,000; Day 3 (midnight balance 101,000) = 98,000. The floor tracks the
    day's BALANCE minus a FIXED 3%-of-initial amount (not 3% of the day
    start).
    """
    ra = _make(initial=100_000.0)
    assert ra.daily_loss_floor(100_000.0) == pytest.approx(97_000.0)
    assert ra.daily_loss_floor(102_000.0) == pytest.approx(99_000.0)
    assert ra.daily_loss_floor(101_000.0) == pytest.approx(98_000.0)

    # The same numbers through the engine path (day rolls at Toronto midnight).
    ra.update_account_state(equity=100_000.0, balance=100_000.0, now=DAY1)
    assert ra.daily_loss_floor() == pytest.approx(97_000.0)
    ra.update_account_state(equity=101_500.0, balance=102_000.0, now=DAY2)
    assert ra.daily_loss_floor() == pytest.approx(99_000.0)
    ra.update_account_state(equity=100_500.0, balance=101_000.0, now=DAY3)
    assert ra.daily_loss_floor() == pytest.approx(98_000.0)


def test_a6_maximum_loss_trailing_worked_example(tmp_path):
    """A6: FTMO's published Maximum Loss (1-Step trailing) example.

    $100,000 account: Day 1 = $90,000; Day 2 (midnight balance $104,000) =
    $94,000; Day 3 (midnight $103,000) = $94,000 — the floor rises to the
    best midnight balance and NEVER falls.
    """
    ra = _make(initial=100_000.0)
    ra.update_account_state(equity=100_000.0, balance=100_000.0, now=DAY1)
    assert ra.max_loss_floor() == pytest.approx(90_000.0)
    ra.update_account_state(equity=103_000.0, balance=104_000.0, now=DAY2)
    assert ra.max_loss_floor() == pytest.approx(94_000.0)
    ra.update_account_state(equity=102_000.0, balance=103_000.0, now=DAY3)
    assert ra.max_loss_floor() == pytest.approx(94_000.0)  # trailing holds


def test_a6_equity_basis_includes_floating_pnl(tmp_path):
    """A6: the daily limit is an EQUITY floor — floating P&L counts.

    Balance alone sits at -2.0% (would pass); equity with the open
    position's floating loss sits at -3.5% -> the global daily gate trips.
    """
    ra = _make(initial=10_000.0)
    ra.update_account_state(equity=9_650.0, balance=9_800.0, now=DAY1)
    assert ra.metrics(now=DAY1)["daily_loss_pct"] == pytest.approx(0.035)
    d = ra.check(strategy_id="a", symbol="EURUSD", tf=5,
                 risk_fraction=0.004, now=DAY1)
    assert d.gate == "daily_loss"
    assert d.metrics["basis"] == "equity"


def test_a6_day_boundary_divergence_is_recorded(tmp_path):
    """A6/spec: internal boundary = Toronto (ftmo_guard, Owner 2026-07-17);
    FTMO's documented boundary = 00:00 CE(S)T. The divergence stays recorded
    and testable — silent drift is a defect."""
    ra = _make()
    usage = ra.caps_usage(now=DAY1)
    assert "America/Toronto" in usage["day_boundary"]
    assert "CE(S)T" in usage["ftmo_reporting_boundary"]
    assert arisk.trading_date(DAY1) == "2026-11-04"
    # DST check: November 2026 — Toronto is on EST (UTC-5), Prague on CET
    # (UTC+1). Toronto's day rolls at 05:00 UTC; Prague's rolled at 23:00
    # UTC the previous evening — the two boundaries genuinely diverge by
    # ~6 hours, which is exactly why the divergence is recorded (A6).
    utc = timezone.utc
    assert arisk.trading_date(datetime(2026, 11, 5, 4, 59, tzinfo=utc)) == "2026-11-04"
    assert arisk.trading_date(datetime(2026, 11, 5, 5, 1, tzinfo=utc)) == "2026-11-05"
    # The SAME instants are already Nov 5 in Prague (FTMO's documented day).
    prague = lambda dt: dt.astimezone(arisk._FTMO_REPORTING_TZ).strftime("%Y-%m-%d")
    assert prague(datetime(2026, 11, 5, 4, 59, tzinfo=utc)) == "2026-11-05"
    assert prague(datetime(2026, 11, 5, 0, 30, tzinfo=utc)) == "2026-11-05"
    # ...while Toronto is still on Nov 4 at that last instant — the budgets
    # reset ~6h apart. Cutover is scheduled AT the FTMO boundary (AME-17).


# ---------------------------------------------------------------------------
# Promo-gate telemetry (REQ AME-15) — same formula as the daily cap
# ---------------------------------------------------------------------------


def test_promo_telemetry_uses_same_formula(tmp_path):
    """Clean-day count, closed trades, day cleanliness from the A6 formula.

    A day is un-clean iff equity touched the day's Maximum Daily Loss floor
    (defined ONCE in ame_risk, same formula as the cap).
    """
    deals = [
        {"ts": "2026-11-03T15:00:00+00:00", "pnl": 100.0},
        {"ts": "2026-11-04T13:00:00+00:00", "pnl": 50.0},
    ]
    journal = ajrn.JournalBus(tmp_path)
    ra = _make(journal=journal, deals=deals)
    ra.seed_from_deals(deals, now=DAY1)
    ra.update_account_state(equity=10_150.0, balance=10_150.0, now=DAY1)
    promo = ra.promo_counters(now=DAY1)
    assert promo["closed_trade_count"] == 2
    assert promo["day_cleanliness"]["2026-11-04"] is True  # min equity > floor
    assert promo["clean_day_count"] >= 1

    # Touch the floor -> the day un-cleans (equity below the daily floor).
    ra.update_account_state(equity=9_600.0, balance=9_600.0, now=DAY1)
    assert ra.promo_counters(now=DAY1)["day_cleanliness"]["2026-11-04"] is False

    # The day rolls: cleanliness closes out from the SAME formula.
    ra.update_account_state(equity=9_700.0, balance=9_700.0, now=DAY2)
    promo2 = ra.promo_counters(now=DAY2)
    assert promo2["day_cleanliness"]["2026-11-04"] is False
    assert "same formula" in promo2["clean_rule"]
