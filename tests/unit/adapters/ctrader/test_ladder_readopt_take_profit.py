"""Card 75ed54f7 — the read-opt re-adoption must never crash on a missing TP.

Live defect (2026-12-16): the periodic READ-OPT sweep built a signal-like
namespace WITHOUT ``take_profit_1``, while the ladder gate and the
registration seam dereferenced ``signal.take_profit_1`` unconditionally. The
AttributeError was swallowed by the gate's generic ``except`` into a
``gate_error`` DEFERRED — silent for ~2 h across both live demo-roster
slots (positions 311099007 / 311099000).

Pins (AC1–AC4):
  * the read-opt namespace ALWAYS carries ``take_profit_1`` — the row's
    broker TP, or None when the row has none (the field EXISTS, its value
    may be None);
  * a namespace WITHOUT the field never raises and never GRANTS — it
    DEFERRED with a reason that NAMES the missing field;
  * the fail-closed DEFERRED semantics are unchanged: a missing TP is
    DEFERRED, never GRANTED; the rehydrate path is untouched.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine
from forex_bot.adapters.ctrader.ladder import L2_DEFAULT_CONFIG, LadderController

ENTRY = 100.0
SL = 99.0
RISK = abs(ENTRY - SL)  # 1.0
TP = 105.0  # +5R broker TP

PID = "311099007"


class FakeFeed:
    """Minimal market feed: one reconcile snapshot, no reconcile tracking."""

    def __init__(self, rows):
        self.rows = list(rows)
        self.calls = 0

    def reconcile_positions(self):
        self.calls += 1
        return list(self.rows)

    def track_position_for_reconcile(self, *args, **kwargs):
        return None


def make_engine(rows):
    """Engine mock with a REAL LadderController and the REAL seam."""
    eng = ForwardTestEngine.__new__(ForwardTestEngine)
    eng._lock = MagicMock()
    eng._ladder = LadderController(L2_DEFAULT_CONFIG, None, None)
    eng._ladder_gate_row_reader = None
    eng._market_feed = FakeFeed(rows)
    eng._blend_runner = None
    eng._unmanaged_position_ids = {}
    eng._deferred_position_ids = {}
    eng._retryable_registration_ids = {}
    return eng


def row(pid=PID, *, tp=TP, entry=ENTRY, sl=SL, volume=39.0,
        symbol="EURUSD", direction="long"):
    """One reconcile row in the engine's position shape."""
    return {
        "position_id": pid, "symbol": symbol, "direction": direction,
        "volume": volume, "entry_price": entry, "stop_loss": sl,
        "take_profit": tp,
    }


def broker_position(pid=PID, *, tp=TP):
    """Broker Position shape for the rehydrate branch."""
    return SimpleNamespace(
        position_id=int(pid),
        entry_price=ENTRY,
        stop_loss=SL,
        volume=39.0,
        direction=SimpleNamespace(value="long"),
        symbol="EURUSD",
        take_profit=tp,
    )


def capture_signal(engine):
    """Wrap the real seam so the test can inspect the namespace it built."""
    captured = {}
    real = engine._register_ladder_position_live

    def spy(signal, position_id, **kwargs):
        captured[str(position_id)] = signal
        return real(signal, position_id, **kwargs)

    engine._register_ladder_position_live = spy
    return captured


def messages(caplog):
    return [r.getMessage() for r in caplog.records]


# ── AC1: the read-opt namespace always carries take_profit_1 ───────────────


class TestReadoptNamespace:
    def test_namespace_always_carries_take_profit_1(self, caplog):
        """AC1: the read-opt signal-like namespace carries the row's TP —
        the field EXISTS even when the row has none (value None)."""
        engine = make_engine([row()])
        captured = capture_signal(engine)
        with caplog.at_level(logging.WARNING):
            engine._periodic_readopt_ladder_positions()
        signal = captured[PID]
        assert hasattr(signal, "take_profit_1")
        assert signal.take_profit_1 == pytest.approx(TP)

    def test_namespace_carries_none_when_the_row_has_no_tp(self, caplog):
        """AC1: no TP in the row ⇒ the field EXISTS with value None (the
        gate then falls back to far_tp_r, exactly as the rehydrate path)."""
        engine = make_engine([row(tp=None)])
        captured = capture_signal(engine)
        with caplog.at_level(logging.WARNING):
            engine._periodic_readopt_ladder_positions()
        signal = captured[PID]
        assert hasattr(signal, "take_profit_1")
        assert signal.take_profit_1 is None


# ── AC2/AC3: the read-opt path no longer crashes, and stays DEFERRED ───────


class TestReadoptOutcome:
    def test_readopt_registers_deferred_without_gate_error(self, caplog):
        """AC2/AC3: the read-opt re-adoption registers DEFERRED (tracked, not
        managed) with a SPECIFIC reason — never the generic ``gate_error``,
        and never a silent non-registration."""
        engine = make_engine([row()])
        with caplog.at_level(logging.WARNING):
            engine._periodic_readopt_ladder_positions()
        state = engine._ladder.state(PID)
        assert state is not None, "the position was not registered at all"
        assert state.ladder_managed is False, "fail-closed DEFERRED required"
        msgs = messages(caplog)
        assert any("ladder gate: DEFERRED pid=311099007" in m for m in msgs), msgs
        assert not any("gate_error" in m for m in msgs), msgs
        assert not any("live registration failed" in m for m in msgs), msgs

    def test_readopt_carries_the_row_tp_into_target_r(self, caplog):
        """The row's broker TP is preserved as the ladder's target_r (the
        rehydrate branch's semantics), not the variant far_tp_r."""
        engine = make_engine([row()])
        with caplog.at_level(logging.WARNING):
            engine._periodic_readopt_ladder_positions()
        state = engine._ladder.state(PID)
        assert state.target_r == pytest.approx((TP - ENTRY) / RISK)

    def test_readopt_without_tp_is_deferred_not_granted(self, caplog):
        """AC2: a row WITHOUT a TP still DEFERRED (E2-unknown) — never
        GRANTED, never an exception."""
        engine = make_engine([row(tp=None)])
        with caplog.at_level(logging.WARNING):
            engine._periodic_readopt_ladder_positions()
        state = engine._ladder.state(PID)
        assert state is not None
        assert state.ladder_managed is False
        msgs = messages(caplog)
        assert any("ladder gate: DEFERRED pid=311099007" in m for m in msgs), msgs
        assert not any("gate_error" in m for m in msgs), msgs


# ── AC3: a namespace WITHOUT the field is loud and specific ────────────────


class TestMissingField:
    def test_missing_field_is_deferred_and_names_the_field(self, caplog):
        """AC3: a signal-like namespace WITHOUT take_profit_1 must not
        raise, must DEFER (fail-closed), and the reason must NAME the
        missing field instead of reading as a generic ``gate_error``."""
        engine = make_engine([])
        signal = SimpleNamespace(
            entry_price=ENTRY,
            stop_loss=SL,
            direction="long",
            volume=39.0,
            symbol="EURUSD",
            # NOTE: no take_profit_1 — the read-opt defect's shape.
        )
        with caplog.at_level(logging.WARNING):
            engine._register_ladder_position_live(signal, int(PID))
        state = engine._ladder.state(PID)
        assert state is not None, "the position must still be tracked"
        assert state.ladder_managed is False, "fail-closed DEFERRED required"
        msgs = messages(caplog)
        assert any("reason=take_profit_1_missing" in m for m in msgs), msgs
        assert not any("gate_error" in m for m in msgs), msgs
        assert not any("live registration failed" in m for m in msgs), msgs

    def test_missing_field_never_grants(self, caplog):
        """AC2: whatever else happens, a missing TP never yields a
        GRANTED gate outcome."""
        engine = make_engine([])
        granted, reason, far_tp, reads = engine._evaluate_ladder_gate(
            SimpleNamespace(
                entry_price=ENTRY, stop_loss=SL, direction="long",
                volume=39.0, symbol="EURUSD",
            ),
            PID,
            wire_tp=TP,
        )
        assert granted is False
        assert reason == "take_profit_1_missing"
        assert far_tp is None
        assert reads == 0


# ── AC4: the rehydrate path is unchanged ───────────────────────────────────


class TestRehydrateUnchanged:
    def test_rehydrate_path_still_defers_with_its_own_reason(self, caplog):
        """AC4: the rehydrate branch keeps its own outcome — a present
        take_profit_1 (the broker TP) still DEFERRED with
        ``e1_unknown_rehydrate``, NOT the new missing-field reason."""
        engine = make_engine([])
        with caplog.at_level(logging.WARNING):
            engine._rehydrate_startup_positions([broker_position()])
        state = engine._ladder.state(PID)
        assert state is not None
        assert state.ladder_managed is False
        msgs = messages(caplog)
        assert any("reason=e1_unknown_rehydrate" in m for m in msgs), msgs
        assert not any("take_profit_1_missing" in m for m in msgs), msgs

    def test_rehydrate_without_tp_keeps_the_far_tp_r_fallback(self, caplog):
        """AC4: a rehydrated position WITHOUT a broker TP keeps the
        far_tp_r fallback (present-but-None field), unchanged."""
        engine = make_engine([])
        with caplog.at_level(logging.WARNING):
            engine._rehydrate_startup_positions([broker_position(tp=None)])
        state = engine._ladder.state(PID)
        assert state is not None
        assert state.ladder_managed is False
        assert state.target_r is None
        msgs = messages(caplog)
        assert not any("take_profit_1_missing" in m for m in msgs), msgs
