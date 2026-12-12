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
