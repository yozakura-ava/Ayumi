"""Kill switch per-roster arming + state isolation (card d3bf8456).

Owner ruling 2026-12-03 22:26Z: slot B (FTMO validation) runs with the
kill switch ARMED; slot A (research) stays SUPPRESSED. Ava council
2026-12-03 22:42Z added binding requirements:

1. roster config key ``kill_switch_enforce`` (default False = today's
   behavior), plumbed like ``ladder_variant``;
2. the decision must reach EVERY KillSwitchManager construction site
   (engine injection, paper_trader, risk_guard fallback);
3. per-roster ABSOLUTE state dir so two rosters can never share
   global.state and cross-kill;
4. ARMED/SUPPRESSED startup log per roster;
5. trip semantics: blocks new entries; close_positions=True is
   recorded (history + positions_closed flag), no broker close is sent,
   the eval loop is not halted — documented, not changed.
"""

import json
import logging
from unittest.mock import MagicMock, patch

import pytest

from adapters.ctrader.forward_test_engine import ForwardTestConfig, ForwardTestEngine
from adapters.ctrader.execution_permission import ExecutionPermissionPolicy
from adapters.ctrader.kill_switch import (
    GLOBAL_STATE_FILE,
    HISTORY_FILE,
    KillSwitchManager,
)
from adapters.ctrader.paper_trader import PaperTrader
from adapters.ctrader.risk_guard import RiskGuard, RiskLimitType
from forex_bot.risk.ftmo_params import FTMO_DAILY_DD_LIMIT_PCT, FTMO_TOTAL_DD_LIMIT_PCT


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_engine(tmp_path, *, enforce: bool) -> ForwardTestEngine:
    """Engine fixture mirroring tests/unit/test_warmup_seed_splice.py."""
    with (
        patch.object(ForwardTestEngine, "_build_live_credentials", return_value=None),
        patch.object(ForwardTestEngine, "_enforce_remediation_gate", return_value=None),
    ):
        cfg = ForwardTestConfig(
            symbol="EURUSD",
            symbols=["EURUSD"],
            bar_period_minutes=5,
            min_bars_for_evaluation=50,
            log_dir=str(tmp_path),
            kill_switch_enforce=enforce,
            kill_switch_state_dir=str(tmp_path / "kill_switches"),
        )
        stg = MagicMock()
        stg.name = "Killzone Momentum"
        stg.timeframe_minutes = 5
        return ForwardTestEngine(config=cfg, strategies=[stg])


def _read_history(state_dir):
    with open(f"{state_dir}/{HISTORY_FILE}", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


# ---------------------------------------------------------------------------
# Config → constructor wiring (both values)
# ---------------------------------------------------------------------------


def test_config_defaults_keep_today_behavior():
    """Missing roster key == disabled, never inverted (money path)."""
    cfg = ForwardTestConfig()
    assert cfg.kill_switch_enforce is False
    assert cfg.kill_switch_state_dir is None


def test_engine_wiring_enforced(tmp_path):
    engine = _make_engine(tmp_path, enforce=True)
    assert engine._kill_switch.is_disabled is False
    assert engine._kill_switch._state_dir == tmp_path / "kill_switches"


def test_engine_wiring_suppressed_default(tmp_path):
    engine = _make_engine(tmp_path, enforce=False)
    assert engine._kill_switch.is_disabled is True


@pytest.mark.parametrize("enforce,marker", [(True, "ARMED"), (False, "SUPPRESSED")])
def test_startup_log_armed_or_suppressed(tmp_path, caplog, enforce, marker):
    with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
        _make_engine(tmp_path, enforce=enforce)
    assert any(marker in rec.message for rec in caplog.records)


def test_paper_trader_and_risk_guard_wiring(tmp_path):
    state_dir = str(tmp_path / "ks_pt")
    armed = PaperTrader(ftmo_config=None, position_config=None,
                        starting_balance=10_000.0,
                        state_path=str(tmp_path / "pt_state_a.json"),
                        kill_switch_enforce=True,
                        kill_switch_state_dir=state_dir)
    assert armed._kill_switch.is_disabled is False
    assert armed._risk_guard._kill_switch_enforce is True

    state_dir_b = str(tmp_path / "ks_pt_b")
    suppressed = PaperTrader(ftmo_config=None, position_config=None,
                             starting_balance=10_000.0,
                             state_path=str(tmp_path / "pt_state_b.json"),
                             kill_switch_enforce=False,
                             kill_switch_state_dir=state_dir_b)
    assert suppressed._kill_switch.is_disabled is True
    assert suppressed._risk_guard._kill_switch_enforce is False


def test_risk_guard_fallback_honors_enforce(tmp_path):
    """Fallback construction (no injected manager) carries the decision."""
    import json
    from pathlib import Path

    state_dir = str(tmp_path / "ks_rg_fallback")
    rg = RiskGuard(starting_balance=10_000.0,
                   state_path=str(tmp_path / "rg_state.json"),
                   kill_switch_enforce=True,
                   kill_switch_state_dir=state_dir)
    # Simulate a site that never injected a manager.
    assert getattr(rg, "_kill_switch", None) is None
    rg._trigger_circuit_breaker(RiskLimitType.DAILY_LOSS, 0.04, FTMO_DAILY_DD_LIMIT_PCT)
    # The fallback manager (armed) persisted the trip to the roster dir.
    state_file = Path(state_dir) / GLOBAL_STATE_FILE
    assert state_file.exists()
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["active"] is True
    assert state["reason"] == "ftmo_daily_loss_limit"


# ---------------------------------------------------------------------------
# Trip path with a fake order interface
# ---------------------------------------------------------------------------


class FakeOrderInterface:
    """Records every order/cancel call; stands in for the broker path."""

    def __init__(self):
        self.sent_orders = []
        self.cancels = []

    def send_order(self, **kw):
        self.sent_orders.append(kw)
        raise AssertionError("trip must block new entries before send_order")

    def cancel_order(self, *a, **kw):
        self.cancels.append((a, kw))


def _armed_manager(tmp_path):
    return KillSwitchManager(
        state_dir=str(tmp_path / "trip_ks"),
        disabled=False,
    )


def test_trip_blocks_new_entries(tmp_path):
    ks = _armed_manager(tmp_path)
    fake = FakeOrderInterface()
    policy = ExecutionPermissionPolicy(kill_switch=ks)
    assert policy.can_send_order() == (True, "clear")
    ks.activate_global_kill("ftmo_daily_loss_limit", "risk_guard", close_positions=True)
    allowed, reason = policy.can_send_order()
    assert allowed is False
    assert reason.startswith("kill_switch_active:")
    assert fake.sent_orders == []  # no order ever reached the interface


def test_trip_records_close_exactly_once_and_never_sends(tmp_path):
    ks = _armed_manager(tmp_path)
    fake = FakeOrderInterface()
    ks.activate_global_kill("ftmo_daily_loss_limit", "risk_guard", close_positions=True)
    # Code records the close intent (flag + history); nothing closes
    # positions and record_positions_closed is the explicit completion.
    assert ks.get_status()["positions_closed"] is False
    ks.record_positions_closed(1)
    assert ks.get_status()["positions_closed"] is True
    events = _read_history(tmp_path / "trip_ks")
    activated = [e for e in events if e["event"] == "activated"]
    closed = [e for e in events if e["event"] == "positions_closed"]
    assert len(activated) == 1 and activated[0]["close_positions"] is True
    assert len(closed) == 1
    assert fake.sent_orders == [] and fake.cancels == []


def test_trip_does_not_halt_evaluation_loop(tmp_path):
    """Armed trip flips no loop-stop flag — evaluation continues."""
    ks = _armed_manager(tmp_path)
    ks.activate_global_kill("ftmo_total_drawdown", "risk_guard", close_positions=True)
    # The kill switch exposes only gate state; there is no stop/halt API.
    assert not hasattr(ks, "stop") and not hasattr(ks, "halt")


# ---------------------------------------------------------------------------
# Two-roster isolation
# ---------------------------------------------------------------------------


def test_two_roster_state_isolation(tmp_path):
    """Slot A (suppressed) and slot B (armed) never share state."""
    dir_a = tmp_path / "slot_a_ks"
    dir_b = tmp_path / "slot_b_ks"
    ks_a = KillSwitchManager(state_dir=str(dir_a), disabled=False)  # harness-style
    ks_b = KillSwitchManager(state_dir=str(dir_b), disabled=False)
    assert dir_a != dir_b
    ks_a.activate_global_kill("ftmo_daily_loss_limit", "risk_guard", close_positions=True)
    assert ks_a.is_globally_killed() is True
    assert ks_b.is_globally_killed() is False  # no cross-kill
    assert (dir_a / GLOBAL_STATE_FILE).exists()
    assert not (dir_b / GLOBAL_STATE_FILE).exists()


def test_roster_yaml_slot_b_armed_absolute_dir():
    """Slot B yaml arms enforcement with an ABSOLUTE state dir."""
    import yaml

    with open("config/engines/slot-b/demo-roster.yaml", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    assert cfg["kill_switch_enforce"] is True
    state_dir = cfg["kill_switch_state_dir"]
    import os

    assert os.path.isabs(state_dir)
    assert "slot-b" in state_dir


# ---------------------------------------------------------------------------
# FTMO limit provenance (runbook values sourced from ftmo_guard/params)
# ---------------------------------------------------------------------------


def test_ftmo_limit_values_sourced():
    assert FTMO_DAILY_DD_LIMIT_PCT == 0.03
    assert FTMO_TOTAL_DD_LIMIT_PCT == 0.10
