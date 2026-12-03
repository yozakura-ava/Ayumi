"""Ladder LIVE-fill registration tests (card 562710ed).

Bug
---
In live broker mode the paper trader is bypassed entirely, so
``ForwardTestEngine._on_trade_executed`` (the ONLY caller of
``_register_ladder_position``) never fires. LadderController therefore
tracked ZERO live positions in the variant lane: every live fill fell
back to F1 exit geometry.

Fix
---
``ForwardTestEngine._register_ladder_position_live(signal, position_id,
filled_volume)`` is called from each live FILLED branch, right alongside
``_register_blend_position_mapping``:

  1. ``_execute_signal_live`` synchronous FILLED + inline SL/TP branch.
  2. ``_execute_signal_live`` synchronous FILLED + amend-SL/TP fallback.
  3. ``_release_late`` late-fill FILLED branch.

Guards mirror the paper-mode helper (bad geometry → F1-fallback warning,
never a raise); the whole body is wrapped defensively.

Tests use the ``ForwardTestEngine.__new__`` engine-mock pattern from
``tests/unit/test_blend_position_mapping_live.py``.
"""

from __future__ import annotations

import ast
import logging
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine
from forex_bot.adapters.ctrader.ladder import L1_OWNER_CONFIG, LadderController
from forex_bot.adapters.ctrader.models import CTraderTradeSignal, TradeDirection

ENGINE = (
    Path(__file__).resolve().parents[4]
    / "src" / "forex_bot" / "adapters" / "ctrader" / "forward_test_engine.py"
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def engine_mock():
    """Minimal ``ForwardTestEngine`` with ``__init__`` bypassed."""
    with patch.object(ForwardTestEngine, "__init__", return_value=None):
        engine = ForwardTestEngine.__new__(ForwardTestEngine)
        engine._lock = MagicMock()
    return engine


@pytest.fixture
def ladder_controller():
    return LadderController(L1_OWNER_CONFIG, None, None)


def _signal(**overrides):
    kwargs = dict(
        symbol="USDJPY",
        direction=TradeDirection.SHORT,
        entry_price=150.123,
        stop_loss=151.0,
        take_profit_1=148.5,
        take_profit_2=147.0,
        take_profit_3=145.0,
        volume=0.10,
        confidence=0.65,
        rationale="test_ladder_live_registration",
        timestamp=datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc),
        strategy_id="strat-unit",
    )
    kwargs.update(overrides)
    return CTraderTradeSignal(**kwargs)


# ---------------------------------------------------------------------------
# A. Helper behavior
# ---------------------------------------------------------------------------


class TestRegisterLadderPositionLive:
    def test_happy_path_registers_with_real_controller(self, engine_mock, ladder_controller):
        """Valid signal + int positionId → the controller manages the
        position with entry/risk geometry from the signal and the
        broker-side filled volume."""
        engine_mock._ladder = ladder_controller

        engine_mock._register_ladder_position_live(_signal(), 7654321, 0.25)

        assert ladder_controller.is_managed("7654321") is True
        snap = ladder_controller.snapshot()
        assert len(snap) == 1
        row = snap[0]
        assert row["entry_price"] == pytest.approx(150.123)
        # risk_dist = |entry − sl| = |150.123 − 151.0|
        assert row["risk_dist"] == pytest.approx(0.877)
        assert row["side"] == "short"
        assert row["original_volume"] == pytest.approx(0.25)
        assert row["remaining_volume"] == pytest.approx(0.25)

    def test_ladder_none_is_silent_noop(self, engine_mock):
        """_ladder unset (config.ladder_variant None — the default F1
        baseline arm) → hard no-op, no controller touch."""
        engine_mock._ladder = None
        # Must not raise.
        engine_mock._register_ladder_position_live(_signal(), 7654321, 0.25)

    @pytest.mark.parametrize("bad_pid", [None, 0, "abc", "99999"])
    def test_invalid_position_id_is_noop(self, engine_mock, ladder_controller, bad_pid):
        engine_mock._ladder = ladder_controller
        engine_mock._register_ladder_position_live(_signal(), bad_pid, 0.25)
        assert ladder_controller.managed_ids() == []

    def test_volume_falls_back_to_signal_volume(self, engine_mock, ladder_controller):
        engine_mock._ladder = ladder_controller
        engine_mock._register_ladder_position_live(_signal(), 1, None)
        assert ladder_controller.snapshot()[0]["original_volume"] == pytest.approx(0.10)

    def test_bad_geometry_warns_and_falls_back(self, engine_mock, ladder_controller, caplog):
        """entry<=0 / volume<=0 / missing SL / zero risk distance each log
        the F1-fallback warning and never raise."""
        engine_mock._ladder = ladder_controller
        with caplog.at_level(logging.WARNING):
            engine_mock._register_ladder_position_live(_signal(entry_price=0.0), 1, 0.25)
            engine_mock._register_ladder_position_live(_signal(stop_loss=None), 2, 0.25)
            engine_mock._register_ladder_position_live(_signal(), 3, 0.0)
            engine_mock._register_ladder_position_live(_signal(entry_price=151.0, stop_loss=151.0), 4, 0.25)
        assert ladder_controller.managed_ids() == []
        warnings = [r for r in caplog.records if "falls back" in r.getMessage() and "F1 exit geometry" in r.getMessage()]
        assert len(warnings) == 4

    def test_controller_exception_swallowed(self, engine_mock, caplog):
        """A registration bug inside the controller must never propagate
        into order dispatch."""
        controller = MagicMock()
        controller.register.side_effect = RuntimeError("boom")
        controller.is_managed.return_value = False
        engine_mock._ladder = controller
        with caplog.at_level(logging.ERROR):
            # Must not raise.
            engine_mock._register_ladder_position_live(_signal(), 1, 0.25)
        assert any("ladder" in r.getMessage().lower() for r in caplog.records)

    def test_signal_direction_enum_accepted(self, engine_mock, ladder_controller):
        """TradeDirection enums carry .value; both directions register."""
        engine_mock._ladder = ladder_controller
        engine_mock._register_ladder_position_live(_signal(direction=TradeDirection.LONG), 10, 0.1)
        assert ladder_controller.is_managed("10") is True


# ---------------------------------------------------------------------------
# B. Wire-up — all three live FILLED call sites invoke the helper (AST)
# ---------------------------------------------------------------------------


def _call_names_in_def(tree, def_name):
    """Collect the attribute-call names inside a method definition,
    recursing into nested defs (``_release_late`` is a closure inside
    ``_register_late_fill_callbacks``)."""
    found = []

    def visit(node, inside):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inside = inside or node.name == def_name
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if inside:
                found.append(node.func.attr)
        for child in ast.iter_child_nodes(node):
            visit(child, inside)

    visit(tree, False)
    return found


class TestLiveFilledBranchWiring:
    """Static AST check that every live FILLED branch wires ladder
    registration at the same site as the blend mapping call — defends
    against partial fixes that only patch one branch."""

    def test_all_three_filled_branches_call_helper(self):
        tree = ast.parse(ENGINE.read_text(encoding="utf-8"))
        calls_sync_inline = _call_names_in_def(tree, "_execute_signal_live")
        calls_late = _call_names_in_def(tree, "_register_late_fill_callbacks")
        assert calls_sync_inline.count("_register_ladder_position_live") == 2, (
            "_execute_signal_live must register the ladder in BOTH its "
            "synchronous FILLED branches (inline SL/TP + amend fallback)"
        )
        assert calls_late.count("_register_ladder_position_live") == 1, (
            "_release_late's late-fill FILLED branch must register the ladder"
        )
        # Registration sits right alongside the blend mapping at each site.
        assert calls_sync_inline.count("_register_blend_position_mapping") == 2
        assert calls_late.count("_register_blend_position_mapping") == 1

    def test_simulated_inline_branch_registers(self, engine_mock, ladder_controller):
        """Simulate the inline-FILLED branch's wiring exactly as the
        production code does: extract position_id from the order, call the
        helper with the broker-side volume."""
        engine_mock._ladder = ladder_controller
        order = MagicMock()
        order.order_id = "ayumi-test-001"
        order.position_id = 7654321
        order.volume = 0.5

        signal = _signal()
        position_id = getattr(order, "position_id", None) or getattr(order, "order_id", None)
        engine_mock._register_ladder_position_live(
            signal, position_id, getattr(order, "volume", None)
        )
        assert ladder_controller.is_managed("7654321") is True

    def test_late_fill_branch_passes_ctrader_position_id(self, engine_mock, ladder_controller):
        """The late-fill path hands the extracted ctrader_position_id (int
        from the execution event) to the same helper."""
        engine_mock._ladder = ladder_controller
        engine_mock._register_ladder_position_live(_signal(), 88110022, 0.1)
        assert ladder_controller.is_managed("88110022") is True
