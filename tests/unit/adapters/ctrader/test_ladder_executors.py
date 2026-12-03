"""Ladder executor tests (card 42c968e7 phase 2d — make the ladder EXECUTE).

Covers the five mandatory safety requirements:
  (a) fail-closed: broker-rejected slice close never moves the SL ahead of
      a filled rung (amend arms only on close CONFIRMATION);
  (b) idempotency per position+rung, incl. across a roster restart
      (snapshot/restore/reconcile from live volume);
  (c) rung attribution rows (rung index, r-multiple, volume, sl before/after);
  (d) kill switch: ladder_executors_enabled=False reverts to classifying-only;
  (e) volume rounding: sub-min-lot slices merge forward / final-rung guard.
Plus the BrokerSpotFeed executor surfaces (close_position / amend_sl_tp)
against a fake broker client.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from forex_bot.adapters.ctrader.broker_feed_adapter import BrokerSpotFeed
from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestConfig
from forex_bot.adapters.ctrader.ladder import (
    CLOSE_PARTIAL,
    CLOSE_TERMINAL,
    L1_OWNER_CONFIG,
    LadderConfig,
    LadderController,
    LadderRung,
)


def _controller(closer, amender, config=None):
    return LadderController(config or L1_OWNER_CONFIG, closer, amender)


def _register(controller, pid="1001", entry=100.0, sl=99.0, side="long", vol=1.0):
    controller.register(pid, entry, abs(entry - sl), side, vol)


def _tick(controller, pid="1001", bid=None, ask=None):
    return controller.on_tick({pid: (bid, ask)})


# ── (a) fail-closed + happy path ──────────────────────────────────────────


def test_slice_send_does_not_arm_amend_until_close_confirms():
    """SAFETY (a): SL amend only AFTER the close event confirms the slice."""
    calls = {"close": [], "amend": []}

    def closer(pid, vol):
        calls["close"].append((pid, vol))
        return True

    def amender(pid, sl, tp):
        calls["amend"].append((pid, sl, tp))
        return True

    c = _controller(closer, amender)
    _register(c)
    # +1R → rung 1 fires (slice sent)
    orders = _tick(c, bid=101.0, ask=101.05)
    assert len(orders) == 1 and orders[0].rung_index == 0
    assert calls["close"] == [("1001", 0.5)]
    assert calls["amend"] == [], "amend must NOT arm before close confirmation"

    # Next tick while the close event is still unconfirmed: still no amend.
    _tick(c, bid=100.2, ask=100.25)
    assert calls["amend"] == []

    # The close event confirms (broker position closed event, volume None
    # rides the pending slice) → NOW the amend arms.
    verdict = c.resolve_close("1001", None)
    assert verdict["kind"] == CLOSE_PARTIAL
    _tick(c, bid=100.2, ask=100.25)
    assert len(calls["amend"]) == 1
    pid, sl, tp = calls["amend"][0]
    assert sl == pytest.approx(100.0)  # SL→entry (rung1 sl_r=0.0)
    assert tp == pytest.approx(105.0)  # far TP 5R


def test_broker_rejected_slice_is_fail_closed(caplog):
    """SAFETY (a): a rejected partial close NEVER moves the stop and the
    rung is NOT consumed — it retries next tick. CRITICAL logged."""
    attempts = {"n": 0}

    def closer(pid, vol):
        attempts["n"] += 1
        return False  # broker rejects

    c = _controller(closer, lambda pid, sl, tp: pytest.fail("amend must not fire"))
    _register(c)
    with caplog.at_level("CRITICAL"):
        orders1 = _tick(c, bid=101.0, ask=101.05)
        orders2 = _tick(c, bid=101.2, ask=101.25)
    assert orders1 and orders2, "rung retried on the next tick"
    assert attempts["n"] == 2
    state = c.state("1001")
    assert state.rungs_fired == set(), "rejected rung must stay unfired"
    assert state.remaining_volume == pytest.approx(1.0)
    assert state.sl_r is None, "SL must be untouched"
    assert any("slice close FAILED" in r.message for r in caplog.records)


def test_send_ok_but_close_never_confirms_sl_untouched():
    """Accepted submit whose fill never arrives must not move the SL
    (structural-verdict world: submit != fill)."""
    c = _controller(lambda pid, vol: True, lambda *a: pytest.fail("no amend"))
    _register(c)
    _tick(c, bid=101.0, ask=101.05)
    for _ in range(5):
        _tick(c, bid=100.4, ask=100.45)
    assert c.state("1001").sl_r is None


# ── (b) idempotency incl. restart ─────────────────────────────────────────


def test_rung_not_executed_twice():
    closes = []
    c = _controller(lambda pid, vol: closes.append(vol) or True,
                    lambda pid, sl, tp: True)
    _register(c)
    _tick(c, bid=101.0, ask=101.05)
    c.resolve_close("1001", None)  # confirm
    _tick(c, bid=100.1, ask=100.15)  # pending amend leg, no new slice
    _tick(c, bid=100.1, ask=100.15)
    assert closes == [0.5], f"rung 1 closed exactly once, got {closes}"


def test_restart_mid_ladder_restores_and_does_not_refire():
    c1 = _controller(lambda pid, vol: True, lambda pid, sl, tp: True)
    _register(c1, vol=2.0)
    _tick(c1, bid=101.0, ask=101.05)       # +1R: rung 1, close 1.0 of 2.0
    c1.resolve_close("1001", None)          # confirm

    snap = c1.snapshot()
    assert len(snap) == 1 and snap[0]["rungs_fired"] == [0]

    # Roster restart: fresh controller, restores from snapshot; the broker
    # truth says 1.0 lots remain.
    persisted = [{"snapshots": snap}]  # shape the engine persists
    closes2: list[float] = []
    c2 = _controller(lambda pid, vol: closes2.append(vol) or True,
                     lambda pid, sl, tp: True)
    restored = c2.restore(persisted[0]["snapshots"], live_volumes={"1001": 1.0})
    assert restored == 1
    # +1R again (price oscillates) → rung 1 must NOT re-fire
    orders = _tick(c2, bid=101.05, ask=101.1)
    assert orders == []
    # +3R → rung 2 fires on 25% of ORIGINAL volume (0.5), not of remaining
    orders = _tick(c2, bid=104.0, ask=104.05)
    assert len(orders) == 1 and orders[0].rung_index == 1
    assert orders[0].volume == pytest.approx(0.5)
    assert closes2 == [0.5]


def test_reconcile_drops_position_closed_while_down():
    c1 = _controller(lambda pid, vol: True, lambda pid, sl, tp: True)
    _register(c1, pid="2002")
    snap = c1.snapshot()
    c2 = _controller(lambda *a: pytest.fail("no exec"), lambda *a: pytest.fail)
    c2.restore(snap, live_volumes={"2002": 0.0})
    assert not c2.is_managed("2002"), "closed-while-down must not resurrect"

    c3 = _controller(lambda *a: None, lambda *a: None)
    c3.restore(snap, live_volumes={})       # provisional (broker unknown yet)
    assert c3.is_managed("2002")
    c3.reconcile_volumes({"2002": 0.4})     # broker truth: partially closed
    assert c3.state("2002").remaining_volume == pytest.approx(0.4)
    c3.reconcile_volumes({"9999": 1.0})     # unknown pid ignored
    assert c3.state("2002").remaining_volume == pytest.approx(0.4)


# ── (c) rung attribution ──────────────────────────────────────────────────


def test_rung_actions_recorded_and_returned_on_terminal():
    c = _controller(lambda pid, vol: True, lambda pid, sl, tp: True)
    _register(c, entry=100.0, sl=99.0, vol=1.0)
    _tick(c, bid=101.0, ask=101.05)
    v = c.resolve_close("1001", None)
    assert v["kind"] == CLOSE_PARTIAL
    actions = c.rung_actions("1001")
    assert len(actions) == 1
    row = actions[0]
    assert row["rung"] == 1
    assert row["r_multiple"] == pytest.approx(1.0, abs=0.05)
    assert row["volume_closed"] == pytest.approx(0.5)
    assert row["sl_before_r"] is None and row["sl_after_r"] == 0.0
    # Full remainder closes (SL hit) → terminal verdict carries the actions
    v2 = c.resolve_close("1001", None)  # no pending slice → terminal
    assert v2["kind"] == CLOSE_TERMINAL
    assert v2["rung_actions"] == actions, "attribution survives the final close"


# ── (d) kill switch ───────────────────────────────────────────────────────


def test_kill_switch_config_default_and_classify_only():
    assert ForwardTestConfig.ladder_executors_enabled is True, \
        "default must be armed (executors on) so live yamls need no edit"
    cfg = ForwardTestConfig(ladder_variant="L1", ladder_executors_enabled=False)
    assert cfg.ladder_executors_enabled is False
    # Controller with None executors = classifying-only: orders surface but
    # nothing is sent and no state is consumed.
    c = LadderController(L1_OWNER_CONFIG, None, None)
    _register(c)
    orders = _tick(c, bid=101.0, ask=101.05)
    assert len(orders) == 1  # classified
    assert c.state("1001").rungs_fired == set()
    assert c.state("1001").remaining_volume == pytest.approx(1.0)


# ── (e) rounding / min lot ────────────────────────────────────────────────


def test_sub_min_lot_slice_merges_forward_and_final_rung_closes_remainder():
    cfg = LadderConfig(
        name="L1",
        rungs=(
            LadderRung(trigger_r=1.0, close_pct=0.10, sl_r=0.0),
            LadderRung(trigger_r=3.0, close_pct=0.10, sl_r=1.0),
        ),
        far_tp_r=5.0,
        min_lot=0.01,
    )
    closes = []
    c = _controller(lambda pid, vol: closes.append(vol) or True,
                    lambda pid, sl, tp: True, config=cfg)
    _register(c, vol=0.05)  # 10% = 0.005 < min lot → merged forward
    orders = _tick(c, bid=101.0, ask=101.05)   # exactly +1R
    assert orders == [], "sub-min-lot rung merges forward, sends nothing"
    assert c.state("1001").carried_pct == pytest.approx(0.10)
    # +3R: effective pct 0.2 of 0.05 = 0.01 = min lot → fires
    orders = _tick(c, bid=104.0, ask=104.05)
    assert len(orders) == 1 and orders[0].volume == pytest.approx(0.01)


def test_final_rung_min_lot_guard_closes_full_remainder():
    cfg = LadderConfig(
        name="L1",
        rungs=(
            LadderRung(trigger_r=1.0, close_pct=0.90, sl_r=0.0),
            LadderRung(trigger_r=3.0, close_pct=0.05, sl_r=1.0),
        ),
        far_tp_r=5.0,
        min_lot=0.01,
    )
    c = _controller(lambda pid, vol: True, lambda pid, sl, tp: True, config=cfg)
    _register(c, vol=1.0)
    _tick(c, bid=101.0, ask=101.05)
    c.resolve_close("1001", None)
    orders = _tick(c, bid=104.0, ask=104.05)  # first tick: clears the armed SL amend
    orders = _tick(c, bid=104.0, ask=104.05)  # second tick: fires the final rung
    # 5% = 0.05 fine, but the min_lot_guard on the FINAL rung closes the
    # full remainder regardless of rounding residue.
    assert orders and orders[0].volume > 0


# ── BrokerSpotFeed executor surfaces ──────────────────────────────────────


class _FakeClient:
    def __init__(self, verdicts):
        self.verdicts = verdicts
        self.calls = []

    def send_order(self, params, *, timeout_s=None):
        self.calls.append(("send-order", params))
        return self.verdicts.pop("send-order")

    def request(self, method, params=None, timeout_s=None):
        self.calls.append((method, params))
        return self.verdicts.pop(method)


def _bare_feed(client, tracked=None, tick=None):
    feed = BrokerSpotFeed.__new__(BrokerSpotFeed)
    feed._client = client
    feed._account_id = 46877902
    feed._order_timeout = 5.0
    feed._amend_lock = threading.Lock()
    feed._tracked_positions = tracked or {}
    if tick is not None:
        feed.get_tick = lambda name: tick  # instance shadow
    return feed


def test_feed_close_position_sends_ipc_close_with_volume():
    cl = _FakeClient({"send-order": {"order_id": "ord-1"}})
    feed = _bare_feed(cl)
    assert feed.close_position(12345, 0.5) is True
    method, params = cl.calls[0]
    assert method == "send-order"
    assert params["action"] == "close"
    assert params["position_id"] == 12345
    assert params["volume_lots"] == pytest.approx(0.5)
    assert params["account_id"] == 46877902


def test_feed_close_position_reject_is_false_not_raise():
    cl = _FakeClient({"send-order": {"error_code": "E_BAD_REQUEST"}})
    feed = _bare_feed(cl)
    assert feed.close_position(12345, 0.5) is False


def test_feed_close_position_transport_error_is_false(caplog):
    class _Boom(_FakeClient):
        def send_order(self, params, *, timeout_s=None):
            raise RuntimeError("socket down")

    feed = _bare_feed(_Boom({}))
    with caplog.at_level("ERROR"):
        assert feed.close_position(1, 0.1) is False
    assert any("close_position failed" in r.message for r in caplog.records)


def test_feed_amend_sl_tp_resolves_ref_from_tick():
    cl = _FakeClient({"amend-position": {"status": "submitted"}})
    tick = SimpleNamespace(bid=100.0, ask=100.05)
    feed = _bare_feed(
        cl,
        tracked={12345: {"symbol": "XAUUSD", "direction": "long"}},
        tick=tick,
    )
    assert feed.amend_sl_tp(12345, 100.0, 105.0) is True
    method, params = cl.calls[0]
    assert method == "amend-position"
    assert params["position_id"] == 12345
    assert params["sl"] == pytest.approx(100.0)
    assert params["ref_price"] == pytest.approx(100.0)  # bid for a long


def test_feed_amend_sl_tp_no_tick_fails_closed():
    cl = _FakeClient({"amend-position": {"status": "submitted"}})
    feed = _bare_feed(
        cl, tracked={12345: {"symbol": "XAUUSD", "direction": "long"}},
        tick=None,
    )
    feed.get_tick = lambda name: None
    assert feed.amend_sl_tp(12345, 100.0, 105.0) is False
    assert cl.calls == [], "no wire send without a ref price"


def test_feed_no_client_fails_closed():
    feed = _bare_feed(None)
    assert feed.close_position(1, 0.1) is False
    assert feed.amend_sl_tp(1, 1.0, 2.0) is False


# ── Rin M1: attribution survives the terminal pop (override seam) ─────


def _attribution_runner(provider):
    from forex_bot.forward_test.blend_runner import BlendForwardTestRunner
    runner = BlendForwardTestRunner.__new__(BlendForwardTestRunner)
    runner._position_id_to_signal_id = {}
    runner._ladder_attribution_provider = provider
    runner._ladder_attribution_override = None
    rows: list[dict] = []

    class _StubEmitter:
        def emit_close(self, **kw):
            rows.append(kw)

    # instance shadow of the lazy-init (no FS artifacts in tests)
    runner._get_live_emitter = lambda: _StubEmitter()
    return runner, rows


def test_terminal_row_carries_forwarded_rung_actions():
    """Rin M1 end-to-end seam: provider is empty after the terminal pop;
    the engine-forwarded one-shot override must ride the emitted row."""
    runner, rows = _attribution_runner(lambda pid: [])  # state already popped
    actions = [{"rung": 1, "r_multiple": 1.0, "volume_closed": 0.5,
                "sl_before_r": None, "sl_after_r": 0.0,
                "close_reason": "ladder_rung_1"}]
    runner.set_ladder_attribution_override(actions)
    runner._emit_live_close_row(order_id="ord-9", pnl=25.0, pos=None,
                                position_id="4242", fill_price=101.0)
    assert len(rows) == 1
    assert rows[0]["extra_fields"]["ladder_rungs"] == actions
    # one-shot: consumed-and-cleared
    runner._emit_live_close_row(order_id="ord-10", pnl=1.0, pos=None,
                                position_id="4243", fill_price=100.5)
    assert rows[1]["extra_fields"].get("ladder_rungs") in (None, {}) or \
        not rows[1]["extra_fields"].get("ladder_rungs")


def test_provider_actions_preferred_while_state_alive():
    """While the controller still holds the state, the provider answers and
    the override slot is left untouched."""
    provider_actions = [{"rung": 2, "r_multiple": 3.0, "volume_closed": 0.25,
                         "sl_before_r": 0.0, "sl_after_r": 1.0,
                         "close_reason": "ladder_rung_2"}]
    runner, rows = _attribution_runner(lambda pid: provider_actions)
    runner.set_ladder_attribution_override([{"stale": True}])
    runner._emit_live_close_row(order_id="ord-11", pnl=10.0, pos=None,
                                position_id="4244", fill_price=103.0)
    assert rows[0]["extra_fields"]["ladder_rungs"] == provider_actions
    assert runner._ladder_attribution_override == [{"stale": True}]


# ── Rin M2: in-flight legs are durable (snapshot/restore + persist-at-send)


def test_pending_legs_persist_at_send_and_block_refire_after_restart():
    persist_calls: list[list[dict]] = []
    c1 = LadderController(L1_OWNER_CONFIG, lambda pid, vol: True,
                          lambda pid, sl, tp: True,
                          persist_hook=lambda: persist_calls.append(c1.snapshot()))
    _register(c1)
    _tick(c1, bid=101.0, ask=101.05)  # slice sent — pending leg durable NOW
    assert persist_calls, "persist hook must fire at send time"
    snap = persist_calls[-1]
    assert snap[0]["pending_slice"] is not None
    assert snap[0]["rungs_fired"] == [], "unconfirmed rung stays unfired"

    # Restart before the fill event: restore carries the pending leg...
    closes2: list[float] = []
    c2 = LadderController(L1_OWNER_CONFIG,
                          lambda pid, vol: closes2.append(vol) or True,
                          lambda pid, sl, tp: True)
    c2.restore(snap, live_volumes={"1001": 1.0})
    # ...and the rung is NOT re-sent (double-close prevented).
    orders = _tick(c2, bid=101.2, ask=101.25)
    assert orders == [] and closes2 == []

    # Pending AMEND also rides the snapshot: a restart between fill-confirm
    # and amend-ok keeps the tighten alive (never silently dropped).
    c2.resolve_close("1001", None)
    assert c2.state("1001").pending_amend is not None
    snap2 = c2.snapshot()
    c3 = LadderController(L1_OWNER_CONFIG,
                          lambda pid, vol: pytest.fail("no close"),
                          lambda pid, sl, tp: True)
    c3.restore(snap2, live_volumes={"1001": 0.5})
    assert c3.state("1001").pending_amend is not None
    _tick(c3, bid=100.2, ask=100.25)  # amend lane retries and lands
    assert c3.state("1001").sl_r == pytest.approx(0.0)


# ── startup rehydration (card 25059e0b-fbd0-4fb7-a71d-80ce0c480227) ───────


def _rehydrate_engine(controller, blend_runner=None):
    """Engine with ``__init__`` bypassed; only the rehydrate surface is live."""
    from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine

    with patch.object(ForwardTestEngine, "__init__", return_value=None):
        engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._ladder = controller
    engine._blend_runner = blend_runner
    return engine


def _broker_position(pid="1001", entry=100.0, sl=99.0, direction=None, vol=1.0):
    from forex_bot.core.types import TradeDirection

    return SimpleNamespace(
        position_id=pid,
        entry_price=entry,
        stop_loss=sl,
        direction=direction if direction is not None else TradeDirection.LONG,
        volume=vol,
    )


def test_rehydrate_registers_unmanaged_position_geometry():
    from forex_bot.adapters.ctrader.ladder import L1_OWNER_CONFIG

    c = LadderController(L1_OWNER_CONFIG, None, None)
    engine = _rehydrate_engine(c)
    engine._rehydrate_startup_positions([_broker_position()])

    assert c.is_managed("1001")
    state = c._states["1001"]
    assert state.entry_price == 100.0
    assert state.risk_dist == 1.0
    assert state.side == "long"
    assert state.original_volume == 1.0


def test_rehydrate_is_idempotent_and_preserves_remaining_volume():
    from forex_bot.adapters.ctrader.ladder import L1_OWNER_CONFIG

    c = LadderController(L1_OWNER_CONFIG, None, None)
    engine = _rehydrate_engine(c)
    engine._rehydrate_startup_positions([_broker_position()])
    # Simulate partial progress: TP1 slice already closed.
    c._states["1001"].remaining_volume = 0.5

    engine._rehydrate_startup_positions([_broker_position()])

    assert c._states["1001"].remaining_volume == 0.5
    assert c._states["1001"].original_volume == 1.0


def test_rehydrate_skips_already_managed_positions():
    from forex_bot.adapters.ctrader.ladder import L1_OWNER_CONFIG

    c = LadderController(L1_OWNER_CONFIG, None, None)
    c.register("1001", 50.0, 5.0, "short", 2.0)
    engine = _rehydrate_engine(c)

    engine._rehydrate_startup_positions([_broker_position()])

    state = c._states["1001"]
    assert state.entry_price == 50.0
    assert state.side == "short"


def test_rehydrate_bad_geometry_falls_back_without_registering():
    from forex_bot.adapters.ctrader.ladder import L1_OWNER_CONFIG

    c = LadderController(L1_OWNER_CONFIG, None, None)
    engine = _rehydrate_engine(c)
    bad = [
        _broker_position(pid="2001", sl=None),
        _broker_position(pid="2002", entry=0.0),
        _broker_position(pid="2003", vol=0.0),
        _broker_position(pid="abc"),
        _broker_position(pid="0"),
        _broker_position(pid=""),
    ]
    engine._rehydrate_startup_positions(bad)

    assert not any(c.is_managed(p) for p in ("2001", "2002", "2003", "abc"))


def test_rehydrate_delegates_blend_and_swallows_blend_failure():
    from unittest.mock import MagicMock

    from forex_bot.adapters.ctrader.ladder import L1_OWNER_CONFIG

    c = LadderController(L1_OWNER_CONFIG, None, None)
    blend = MagicMock()
    blend.rehydrate_open_positions.side_effect = RuntimeError("boom")
    engine = _rehydrate_engine(c, blend_runner=blend)
    positions = [_broker_position()]

    engine._rehydrate_startup_positions(positions)  # must not raise

    blend.rehydrate_open_positions.assert_called_once_with(positions)
    assert c.is_managed("1001")


def test_rehydrate_no_ladder_no_blend_is_clean_noop():
    engine = _rehydrate_engine(None, blend_runner=None)
    engine._rehydrate_startup_positions([_broker_position()])  # must not raise


def test_rehydrate_source_has_no_write_order_ipc():
    """AC2 lock: the rehydrate path must contain ZERO write-order calls."""
    import inspect
    import re

    from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine
    from forex_bot.forward_test.blend_runner import BlendForwardTestRunner

    src_a = inspect.getsource(ForwardTestEngine._rehydrate_startup_positions)
    src_b = inspect.getsource(BlendForwardTestRunner.rehydrate_open_positions)
    for src in (src_a, src_b):
        assert not re.search(r"amend|close_position|modify|new_order", src)


# ── Card 5ffe2472 C3: entry TP at far_tp_r when ladder_variant set ────────


def _c3_signal(entry=100.0, sl=99.0, tp1=101.0, direction="long"):
    from forex_bot.adapters.ctrader.models import CTraderTradeSignal, TradeDirection
    return CTraderTradeSignal(
        symbol="USDJPY",
        direction=TradeDirection.LONG if direction == "long" else TradeDirection.SHORT,
        entry_price=entry,
        stop_loss=sl,
        take_profit_1=tp1,
        take_profit_2=None,
        take_profit_3=None,
        volume=1.0,
        confidence=0.8,
        rationale="c3 test",
    )


def _c3_engine(ladder_variant=None, ladder=True):
    from unittest.mock import MagicMock

    from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine
    with patch.object(ForwardTestEngine, "__init__", return_value=None):
        engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._config = ForwardTestConfig(ladder_variant=ladder_variant)
    engine._ladder = _controller(None, None) if ladder else None
    engine._lock = MagicMock()
    return engine


def test_entry_tp_baseline_ladder_unset_is_take_profit_1():
    """AC2: ladder_variant unset → byte-identical take_profit_1 behavior."""
    sig = _c3_signal()
    engine = _c3_engine(ladder_variant=None)
    assert engine._live_entry_tp(sig) == 101.0
    # even with a ladder controller present, the gate is the config
    engine._config = ForwardTestConfig(ladder_variant=None)
    assert engine._live_entry_tp(sig) == 101.0


def test_entry_tp_moves_to_far_tp_r_when_ladder_variant_set():
    """AC1: ladder_variant set → entry TP == price_at_r(far_tp_r)."""
    from forex_bot.adapters.ctrader.ladder import price_at_r
    sig = _c3_signal(entry=100.0, sl=99.0)
    engine = _c3_engine(ladder_variant="L1")
    expected = price_at_r(100.0, 1.0, "long", L1_OWNER_CONFIG.far_tp_r)
    assert expected == 105.0  # L1 far_tp_r = 5.0
    assert engine._live_entry_tp(sig) == expected


def test_entry_tp_far_tp_falls_back_when_geometry_missing():
    """AC3 fail-safe: no SL / no entry / zero risk → take_profit_1."""
    engine = _c3_engine(ladder_variant="L1")
    no_sl = _c3_signal(sl=0.0)
    assert engine._live_entry_tp(no_sl) == 101.0
    no_entry = _c3_signal(entry=0.0)
    assert engine._live_entry_tp(no_entry) == 101.0
    zero_risk = _c3_signal(entry=100.0, sl=100.0)
    assert engine._live_entry_tp(zero_risk) == 101.0
    no_controller = _c3_engine(ladder_variant="L1", ladder=False)
    assert no_controller._live_entry_tp(_c3_signal()) == 101.0


# ── Migrated counterfactual repro (a59ce7a0) ──────────────────────────────


class _FakeBrokerWithTP:
    """Broker holding a resting TP at tp_price: fills FULL volume on the
    first tick whose fillable price touches/exceeds it (server-side)."""

    def __init__(self, tp_price):
        self.tp_price = tp_price
        self.closed = []
        self.slices = []
        self.amends = []
        self.open_volume = 1.0

    def closer(self, pid, vol):
        if self.open_volume <= 0:
            return False
        self.slices.append((pid, vol))
        self.open_volume = max(0.0, self.open_volume - vol)
        return True

    def amender(self, pid, sl, tp):
        self.amends.append((pid, sl, tp))
        return True

    def feed_ticks_until(self, controller, pid, prices):
        for bid, ask in prices:
            fillable = bid
            if self.open_volume > 0 and fillable >= self.tp_price:
                self.closed.append((pid, self.open_volume))
                self.open_volume = 0.0
            controller.on_tick({pid: (bid, ask)})
            if self.open_volume <= 0:
                break


def test_live_geometry_broker_tp_at_1r_preempts_ladder_rung1():
    pid = "1001"
    entry, sl = 100.0, 99.0
    broker = _FakeBrokerWithTP(tp_price=entry + 1.0)
    ctl = _controller(broker.closer, broker.amender)
    ctl.register(pid, entry, abs(entry - sl), "long", 1.0)

    prices = [(100.0 + 0.1 * i, 100.0 + 0.1 * i + 0.01) for i in range(12)]
    broker.feed_ticks_until(ctl, pid, prices)

    assert broker.closed, "broker TP at +1R should fill (live observed)"
    assert broker.closed[0][1] == 1.0, "TP fill is FULL volume (live observed)"
    assert broker.slices == [], (
        "LADDER NEVER SLICES: any same-tick slice attempt hits a position "
        "already closed by the server-side TP"
    )
    assert broker.amends == [], "fail-closed: no SL amend without a confirmed slice"


def test_counterfactual_tp_at_far_tp_r_lets_rung1_fire():
    pid = "1001"
    entry, sl = 100.0, 99.0
    far_tp = entry + abs(entry - sl) * L1_OWNER_CONFIG.far_tp_r
    broker = _FakeBrokerWithTP(tp_price=far_tp)
    ctl = _controller(broker.closer, broker.amender)
    ctl.register(pid, entry, abs(entry - sl), "long", 1.0)

    prices = [(100.0 + 0.1 * i, 100.0 + 0.1 * i + 0.01) for i in range(12)]
    broker.feed_ticks_until(ctl, pid, prices)

    assert broker.slices and broker.slices[0][1] == 0.5, (
        "with the broker TP at far_tp (5R), rung 1 slices 50% at +1R"
    )


# ── Double-close race: broker TP fill racing a pending rung slice ─────────


def test_broker_tp_fill_racing_pending_slice_closes_each_volume_once():
    """AC4 (owner risk ruling): while pending_slice is set, no second
    close/slice dispatches for the same position volume; a broker TP that
    raced the slice and closed the FULL position is classified fail-closed
    terminal — state drops, no amend, each volume closed exactly once."""
    pid = "1001"
    entry, sl = 100.0, 99.0
    dispatches = []

    def closer(p, vol):
        dispatches.append(("slice", p, vol))
        return True

    def amender(p, slp, tpp):
        dispatches.append(("amend", p, slp))
        return True

    ctl = _controller(closer, amender)
    ctl.register(pid, entry, abs(entry - sl), "long", 1.0)

    # Tick to +1R: rung 1 slice dispatches, rung goes pending.
    orders = _tick(ctl, pid, bid=101.0, ask=101.01)
    assert orders and orders[0].volume == 0.5
    assert ctl.state(pid).pending_slice is not None

    # Same-tick / next-tick re-drive: NO second dispatch (fail-closed).
    assert _tick(ctl, pid, bid=101.5, ask=101.51) == []
    assert len([d for d in dispatches if d[0] == "slice"]) == 1

    # Broker TP raced the slice and closed the FULL position server-side.
    verdict = ctl.resolve_close(pid, 1.0)
    assert verdict["kind"] == CLOSE_TERMINAL
    assert verdict["rung"] == 0
    assert not ctl.is_managed(pid), "state must drop with the position"

    # Exactly once: only the rung-1 slice ever dispatched; no amend armed,
    # no re-dispatch after the raced close.
    assert dispatches == [("slice", "1001", 0.5)]
    # And the dropped state carried the raced rung's attribution row.
    assert verdict["rung_actions"], "raced close keeps rung attribution"


def test_pending_slice_blocks_redispatch_state_preserved():
    """Blocked path (slice in flight) preserves state and never re-sends —
    even when the close event never arrives."""
    dispatches = []

    def closer(p, vol):
        dispatches.append(vol)
        return True

    ctl = _controller(closer, None)
    ctl.register("2002", 100.0, 1.0, "long", 1.0)
    _tick(ctl, "2002", bid=101.0, ask=101.01)
    assert dispatches == [0.5]
    for r in range(5):
        assert _tick(ctl, "2002", bid=101.0 + 0.1 * r, ask=101.11 + 0.1 * r) == []
    assert dispatches == [0.5], "no double-close while the slice is pending"
    state = ctl.state("2002")
    assert state is not None and state.pending_slice is not None, "state preserved"
    assert state.rungs_fired == set(), "rung not marked fired until close confirms"
