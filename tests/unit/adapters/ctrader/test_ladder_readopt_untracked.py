from types import SimpleNamespace
from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine


class FakeController:
    def __init__(self):
        self.states = {}

    def is_managed(self, pid):
        return str(pid) in self.states

    def state(self, pid):
        return self.states.get(str(pid))

    def register(self, pid, entry, risk_dist, side, volume, **kwargs):
        self.states[str(pid)] = SimpleNamespace(
            ladder_managed=kwargs.get("ladder_managed", True),
            position_id=str(pid),
            remaining_volume=volume,
        )


def engine_with_controller():
    engine = object.__new__(ForwardTestEngine)
    engine._ladder = FakeController()
    engine._blend_runner = None

    def register(signal, position_id, filled_volume=None, **kwargs):
        engine._ladder.register(
            str(position_id),
            signal.entry_price,
            abs(signal.entry_price - signal.stop_loss),
            signal.direction.value,
            filled_volume,
            symbol=signal.symbol,
            ladder_managed=str(position_id) != "310572031",
        )

    engine._register_ladder_position_live = register
    return engine


def position(pid, *, entry=100.0, sl=99.0, volume=1.0, symbol="EURUSD"):
    return SimpleNamespace(
        position_id=pid,
        entry_price=entry,
        stop_loss=sl,
        volume=volume,
        direction=SimpleNamespace(value="long"),
        symbol=symbol,
        take_profit=105.0,
    )


def test_startup_re_adopts_open_position_after_state_was_dropped():
    """Slot-A leak recovery: an open broker row is re-adopted after a
    terminal unknown-volume close event dropped its old ladder state."""
    engine = engine_with_controller()
    engine._ladder.register("310447598", 100.0, 1.0, "long", 1.0)
    engine._ladder.states.pop("310447598")
    engine._rehydrate_startup_positions([position("310447598")])
    assert engine._ladder.is_managed("310447598")


def test_invalid_open_position_is_loudly_unmanaged():
    """Fail closed: invalid geometry is never registered and its id is
    retained for the periodic health block."""
    engine = engine_with_controller()
    engine._rehydrate_startup_positions(
        [position("310498498", entry=0.0)]
    )
    assert not engine._ladder.is_managed("310498498")
    assert engine._unmanaged_position_ids == {
        "310498498": "incomplete_geometry_or_symbol"
    }


def test_e2_mismatch_is_deferred_and_visible():
    """The known e2 mismatch remains gate-deferred, never force-managed."""
    engine = engine_with_controller()
    engine._rehydrate_startup_positions([position("310572031")])
    assert not engine._ladder.state("310572031").ladder_managed
    assert engine._deferred_position_ids == {"310572031": "gate_a_deferred"}


def test_health_block_reports_ids_once():
    engine = object.__new__(ForwardTestEngine)
    engine._strategy_eval_counts = {}
    engine._unmanaged_position_ids = {"310447598": "registration_rejected"}
    engine._deferred_position_ids = {"310572031": "gate_a_deferred"}
    # The production logger is module-global; this test only checks the
    # method's durable diagnostic inputs through a lightweight call.
    engine._emit_s1_health_lines()
    assert set(engine._unmanaged_position_ids) == {"310447598"}
    assert set(engine._deferred_position_ids) == {"310572031"}


# ---- Card 42efeb37 r1: Rin F1–F4 -------------------------------------

import logging

from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine


class FakeFeed:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def reconcile_positions(self):
        self.calls += 1
        return self.rows


def default_seam(engine):
    def register(signal, position_id, filled_volume=None, **kwargs):
        engine._ladder.register(
            str(position_id),
            signal.entry_price,
            abs(signal.entry_price - signal.stop_loss),
            getattr(getattr(signal, "direction", None), "value", None)
            or str(getattr(signal, "direction", None) or ""),
            filled_volume,
            symbol=signal.symbol,
        )
    return register


def engine_with_periodic_seam(rows, seam=None):
    engine = engine_with_controller()
    engine._market_feed = FakeFeed(rows)
    engine._register_ladder_position_live = seam or default_seam(engine)
    return engine


def row(pid, *, entry=100.0, sl=99.0, volume=39.0, symbol="EURUSD",
        direction="long", tp=105.0):
    return {
        "position_id": pid, "symbol": symbol, "direction": direction,
        "volume": volume, "entry_price": entry, "stop_loss": sl,
        "take_profit": tp,
    }


def test_periodic_sweep_re_adopts_mid_run_dropped_state():
    """Rin F1 (AC1 periodic half): a position whose ladder state is
    dropped MID-RUN is re-adopted by a successful reconcile sweep —
    no restart required."""
    engine = engine_with_periodic_seam([row(310447598)])
    engine._ladder.register("310447598", 100.0, 1.0, "long", 39.0)
    # the mid-run drop (310447598 seam: unknown-volume terminal close)
    engine._ladder.states.pop("310447598")
    engine._periodic_readopt_ladder_positions()
    assert engine._ladder.is_managed("310447598")
    assert engine._unmanaged_position_ids == {}
    assert engine._retryable_registration_ids == {}


def test_periodic_sweep_failure_keeps_previous_diagnostics():
    """Rin F1: a FAILED sweep refreshes nothing — the previous
    UNMANAGED/DEFERRED sets survive (fail-closed)."""

    class BrokenFeed:
        def reconcile_positions(self):
            raise RuntimeError("ipc down")

    engine = engine_with_controller()
    engine._market_feed = BrokenFeed()
    engine._unmanaged_position_ids = {"310999999": "incomplete_geometry_or_symbol"}
    engine._deferred_position_ids = {"310572031": "gate_a_deferred"}
    engine._periodic_readopt_ladder_positions()
    assert engine._unmanaged_position_ids == {
        "310999999": "incomplete_geometry_or_symbol"
    }
    assert engine._deferred_position_ids == {"310572031": "gate_a_deferred"}


def test_transient_registration_failure_is_retryable_not_unmanaged():
    """Rin F3: a registration EXCEPTION is RETRYABLE — surfaced in
    _retryable_registration_ids, retried on the next successful sweep,
    never a terminal UNMANAGED label."""

    calls = {"n": 0}

    def flaky_seam(signal, position_id, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient broker hiccup")
        engine._ladder.register(
            str(position_id), signal.entry_price,
            abs(signal.entry_price - signal.stop_loss),
            "long", signal.volume,
        )

    engine = engine_with_periodic_seam([row(310447598)], seam=flaky_seam)
    engine._periodic_readopt_ladder_positions()
    assert not engine._ladder.is_managed("310447598")
    assert engine._retryable_registration_ids == {
        "310447598": "registration_exception"
    }
    assert engine._unmanaged_position_ids == {}
    # second sweep: seam succeeds, retryable set clears
    engine._periodic_readopt_ladder_positions()
    assert engine._ladder.is_managed("310447598")
    assert engine._retryable_registration_ids == {}
    assert calls["n"] == 2


def test_invalid_geometry_stays_terminal_unmanaged_in_periodic_sweep():
    """Rin F3: true invalid geometry remains terminal UNMANAGED in the
    periodic path and is never retried into a managed state."""
    engine = engine_with_periodic_seam([row(310498498, entry=0.0)])
    engine._periodic_readopt_ladder_positions()
    assert not engine._ladder.is_managed("310498498")
    assert engine._unmanaged_position_ids == {
        "310498498": "incomplete_geometry_or_symbol"
    }
    assert engine._retryable_registration_ids == {}


def test_health_block_emits_s1_line_with_ids(caplog):
    """Rin F4: the periodic block emits a real [S1 Health] log line
    carrying the UNMANAGED and DEFERRED ids."""
    engine = object.__new__(ForwardTestEngine)
    engine._strategy_eval_counts = {}
    engine._strategy_last_eval = {}
    engine._strategy_timeframes = {}
    engine._unmanaged_position_ids = {"310447598": "incomplete_geometry_or_symbol"}
    engine._deferred_position_ids = {"310572031": "gate_a_deferred"}
    engine._retryable_registration_ids = {}
    engine._config = SimpleNamespace(bar_period_minutes=60,
                                     min_bars_for_evaluation=20)
    engine._bars = {}
    engine._lock = __import__("threading").Lock()
    with caplog.at_level(logging.WARNING):
        engine._emit_s1_health_lines()
    s1 = [r for r in caplog.records
          if r.levelno >= logging.WARNING and "[S1 Health] ladder positions" in r.getMessage()]
    assert s1, "no [S1 Health] ladder positions line emitted"
    msg = s1[-1].getMessage()
    assert "310447598" in msg and "310572031" in msg
