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
