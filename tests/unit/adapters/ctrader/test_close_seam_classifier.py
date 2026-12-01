"""Card 7ca2d6d2 — volume-aware close classifier seam, regression pins.

Pins the close-row path (card df83a7e6 behavior) and proves the ladder
partial-close classification changes nothing for existing closes:

  * TERMINAL regression pins: with the ladder DISABLED (config default) and
    with the ladder ENABLED but the position unmanaged, a broker close
    still runs the byte-identical existing path (blend slot release +
    trading.db closed row + streak update), through the REAL delivery
    path (BrokerSpotFeed._dispatch_order_event);
  * PARTIAL: a pending ladder slice close produces NO slot release, NO
    terminal trading.db row, NO streak update, NO on_position_closed
    callback (design §4.2 / R4 zero-tolerance), then the remaining-volume
    close is terminal exactly once;
  * classification failure falls back to TERMINAL (a close is never dropped).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adapters.ctrader.forward_test_engine import ForwardTestConfig
from adapters.ctrader.ladder import L2_DEFAULT_CONFIG, LadderController

from tests.unit.adapters.ctrader.test_broker_feed_close_seam import (
    _build_live_engine,
    _open_and_fill,
)

import adapters.ctrader.forward_test_engine as engine_mod
import data.trading_db as trading_db


def _enable_ladder(engine) -> LadderController:
    """Enable the ladder on an already-built engine (variant config gate)."""
    engine._config.ladder_variant = "L2"
    engine._setup_ladder()
    assert engine._ladder is not None
    assert engine._reach_gate is not None
    return engine._ladder


def _track_managed_position(feed, engine, ctl, *, position_id=4242,
                            entry=2000.0, sl=1990.0, volume=1.0):
    _open_and_fill(feed, position_id=position_id, fill_price=entry)
    ctl.register(str(position_id), entry, abs(entry - sl), "long", volume)
    return position_id


# ── Config gate: default inert, unknown variant rejected ──────────────────

def test_ladder_variant_default_off():
    assert ForwardTestConfig.ladder_variant is None


def test_unknown_ladder_variant_rejected(tmp_path, monkeypatch):
    engine, _feed, _closes = _build_live_engine(tmp_path, monkeypatch)
    engine._config.ladder_variant = "L9"
    with pytest.raises(ValueError):
        engine._setup_ladder()


def test_l2_setup_builds_controller_and_shadow_gate(tmp_path, monkeypatch):
    engine, _feed, _closes = _build_live_engine(tmp_path, monkeypatch)
    ctl = _enable_ladder(engine)
    assert ctl.config is L2_DEFAULT_CONFIG
    # shadow gate present and non-gating (AC3)
    assert engine._reach_gate.observe_entry({"s": "x"}, 0.01) == "would_skip"


# ── Card 42c968e7 arm: L1 registration + yaml rung override ─────────────


def test_l1_variant_registered(tmp_path, monkeypatch):
    """Owner default L1 (50% @+1R SL→entry; 25% @+3R SL→+1R; tail @5R)
    must be selectable alongside L2 (owner ruling 2026-12-01 14:10Z)."""
    from adapters.ctrader.ladder import L1_OWNER_CONFIG

    engine, _feed, _closes = _build_live_engine(tmp_path, monkeypatch)
    engine._config.ladder_variant = "L1"
    engine._setup_ladder()
    assert engine._ladder is not None
    assert engine._ladder.config is L1_OWNER_CONFIG
    assert [(r.trigger_r, r.close_pct, r.sl_r) for r in engine._ladder.config.rungs] == [
        (1.0, 0.50, 0.0),
        (3.0, 0.25, 1.0),
    ]
    assert engine._ladder.config.far_tp_r == 5.0


def test_ladder_rung_yaml_override(tmp_path, monkeypatch):
    """Roster-yaml ladder_rungs/ladder_far_tp_r override the variant's
    rungs (rungs and percentages tunable per owner ruling)."""
    engine, _feed, _closes = _build_live_engine(tmp_path, monkeypatch)
    engine._config.ladder_variant = "L2"
    engine._config.ladder_rungs = [
        {"trigger_r": 0.8, "close_pct": 0.4, "sl_r": 0.1},
        {"trigger_r": 2.0, "close_pct": 0.3, "sl_r": 0.8},
    ]
    engine._config.ladder_far_tp_r = 4.0
    engine._setup_ladder()
    cfg = engine._ladder.config
    assert cfg.name == "L2"  # variant identity preserved
    assert [(r.trigger_r, r.close_pct, r.sl_r) for r in cfg.rungs] == [
        (0.8, 0.4, 0.1),
        (2.0, 0.3, 0.8),
    ]
    assert cfg.far_tp_r == 4.0


def test_ladder_rung_override_fail_loud_on_bad_pct(tmp_path, monkeypatch):
    engine, _feed, _closes = _build_live_engine(tmp_path, monkeypatch)
    engine._config.ladder_variant = "L1"
    engine._config.ladder_rungs = [
        {"trigger_r": 1.0, "close_pct": 0.7, "sl_r": 0.0},
        {"trigger_r": 3.0, "close_pct": 0.6, "sl_r": 1.0},
    ]
    with pytest.raises(ValueError):
        engine._setup_ladder()


def test_ladder_rung_override_ignored_without_variant(tmp_path, monkeypatch):
    """Engine-level gate: with variant None the setup guard never calls
    _setup_ladder, so a stray override cannot arm anything (fail-loud
    validation inside _setup_ladder rejects a None variant)."""
    engine, _feed, _closes = _build_live_engine(tmp_path, monkeypatch)
    engine._config.ladder_rungs = [{"trigger_r": 1.0, "close_pct": 0.5}]
    # Mirror the engine's activation guard exactly:
    if engine._config.ladder_variant is not None:
        engine._setup_ladder()
    assert engine._ladder is None
    with pytest.raises(ValueError):
        engine._setup_ladder()  # direct call with variant None fails loud


# ── TERMINAL regression pins: the close-row path is unchanged ─────────────

def test_disabled_ladder_full_close_releases_slot_and_writes_row(
    tmp_path, monkeypatch,
):
    """Pin 1 — ladder OFF (config default): broker full close → slot
    release + closed row, exactly as card df83a7e6 landed it."""
    engine, feed, closes = _build_live_engine(tmp_path, monkeypatch)
    assert engine._ladder is None  # inert by default
    db_rows: list[dict] = []
    monkeypatch.setattr(trading_db, "insert_closed_trade",
                        lambda **kw: db_rows.append(kw) or True)
    losses_before = engine._consecutive_losses

    _open_and_fill(feed, position_id=4242)
    feed._dispatch_order_event({
        "order_id": "sl-close-1", "kind": "filled", "status": "filled",
        "filled_price": 1.09806, "position_id": 4242, "closed_pnl": -12.5,
    })

    assert closes == [("4242", -12.5)]
    assert len(db_rows) == 1
    assert db_rows[0]["trade_id"] == "4242"
    assert engine._consecutive_losses == losses_before + 1  # streak fed


def test_enabled_ladder_unmanaged_close_is_terminal_passthrough(
    tmp_path, monkeypatch,
):
    """Pin 2 — ladder ON, position NOT managed: identical terminal path."""
    engine, feed, closes = _build_live_engine(tmp_path, monkeypatch)
    _enable_ladder(engine)
    db_rows: list[dict] = []
    monkeypatch.setattr(trading_db, "insert_closed_trade",
                        lambda **kw: db_rows.append(kw) or True)

    _open_and_fill(feed, position_id=777)
    feed._dispatch_order_event({
        "order_id": "sl-close-2", "kind": "filled", "status": "filled",
        "filled_price": 1.09806, "position_id": 777, "closed_pnl": 3.0,
    })

    assert closes == [("777", 3.0)]
    assert len(db_rows) == 1


def test_unknown_variant_flag_isolated_per_engine(tmp_path, monkeypatch):
    """Two engines: enabling the ladder on one must not leak into a fresh
    engine's config default (config is per-instance dataclass)."""
    e1, _f1, _c1 = _build_live_engine(tmp_path, monkeypatch)
    e2, _f2, _c2 = _build_live_engine(tmp_path, monkeypatch)
    _enable_ladder(e1)
    assert e2._ladder is None
    assert e2._config.ladder_variant is None


# ── PARTIAL: slice close must not release the slot / write a row ──────────

def test_pending_slice_close_is_partial_no_slot_release_no_row(
    tmp_path, monkeypatch,
):
    engine, feed, closes = _build_live_engine(tmp_path, monkeypatch)
    ctl = _enable_ladder(engine)
    db_rows: list[dict] = []
    monkeypatch.setattr(trading_db, "insert_closed_trade",
                        lambda **kw: db_rows.append(kw) or True)
    pid = _track_managed_position(feed, engine, ctl, position_id=4242)

    # ladder slice sent (executor faked at the feed level here — drive the
    # controller state directly to park a pending slice of 0.5; phase 2d
    # shape: sl_target/far_tp/sl_r ride the pending dict so the arm-on-
    # confirmation branch can arm the amend)
    state = ctl.state(str(pid))
    state.pending_slice = {"rung_index": 0, "volume": 0.5,
                           "close_reason": "ladder_rung_1",
                           "sl_target": 2000.0, "far_tp": 2030.0,
                           "sl_r": 0.0, "r_at_fire": 0.5}
    losses_before = engine._consecutive_losses
    callbacks: list = []
    engine.register_callback("on_position_closed", lambda p: callbacks.append(p))

    # broker-side slice close event arrives (wire carries no volume)
    feed._dispatch_order_event({
        "order_id": "ladder-slice-1", "kind": "filled", "status": "filled",
        "filled_price": 2005.5, "position_id": pid, "closed_pnl": 25.0,
    })

    # R4 zero-tolerance: NO slot release, NO terminal row, NO streak touch,
    # NO on_position_closed callback
    assert closes == []
    assert db_rows == []
    assert engine._consecutive_losses == losses_before
    assert callbacks == []
    # controller confirmed the slice and holds the remaining volume
    assert state.pending_slice is None
    assert state.remaining_volume == pytest.approx(0.5)
    assert ctl.is_managed(str(pid))  # position still open (0.5 remaining)


def test_remaining_close_after_slice_is_terminal_exactly_once(
    tmp_path, monkeypatch,
):
    engine, feed, closes = _build_live_engine(tmp_path, monkeypatch)
    ctl = _enable_ladder(engine)
    db_rows: list[dict] = []
    monkeypatch.setattr(trading_db, "insert_closed_trade",
                        lambda **kw: db_rows.append(kw) or True)
    pid = _track_managed_position(feed, engine, ctl, position_id=4242)

    state = ctl.state(str(pid))
    state.pending_slice = {"rung_index": 0, "volume": 0.5,
                           "close_reason": "ladder_rung_1",
                           "sl_target": 2000.0, "far_tp": 2030.0,
                           "sl_r": 0.0, "r_at_fire": 0.5}
    feed._dispatch_order_event({
        "order_id": "ladder-slice-1", "kind": "filled", "status": "filled",
        "filled_price": 2005.5, "position_id": pid, "closed_pnl": 25.0,
    })
    assert closes == []  # partial consumed above

    # SL on the remainder → full close of the remaining 0.5 → terminal
    feed._dispatch_order_event({
        "order_id": "sl-close-tail", "kind": "filled", "status": "filled",
        "filled_price": 1999.9, "position_id": pid, "closed_pnl": -3.0,
    })

    assert closes == [(str(pid), -3.0)]
    assert len(db_rows) == 1
    assert not ctl.is_managed(str(pid))  # state dropped on terminal
    # redelivery of the same terminal event is a no-op (feed untracked)
    feed._dispatch_order_event({
        "order_id": "sl-close-tail", "kind": "filled", "status": "filled",
        "filled_price": 1999.9, "position_id": pid, "closed_pnl": -3.0,
    })
    assert closes == [(str(pid), -3.0)]


def test_classification_failure_falls_back_to_terminal(tmp_path, monkeypatch):
    """A classifier exception must never DROP a close — it degrades to the
    existing terminal path (slot released, row written)."""
    engine, feed, closes = _build_live_engine(tmp_path, monkeypatch)
    ctl = _enable_ladder(engine)
    db_rows: list[dict] = []
    monkeypatch.setattr(trading_db, "insert_closed_trade",
                        lambda **kw: db_rows.append(kw) or True)
    pid = _track_managed_position(feed, engine, ctl, position_id=4242)

    def boom(*a, **kw):
        raise RuntimeError("classifier exploded")

    monkeypatch.setattr(ctl, "resolve_close", boom)
    feed._dispatch_order_event({
        "order_id": "sl-close-x", "kind": "filled", "status": "filled",
        "filled_price": 1.09806, "position_id": pid, "closed_pnl": -1.0,
    })
    assert closes == [(str(pid), -1.0)]
    assert len(db_rows) == 1


# ── Position registration on fill ─────────────────────────────────────────

def test_register_ladder_position_from_fill(tmp_path, monkeypatch):
    engine, _feed, _closes = _build_live_engine(tmp_path, monkeypatch)
    ctl = _enable_ladder(engine)

    position = SimpleNamespace(
        position_id="POS-9", entry_price=2000.0, stop_loss=1990.0,
        volume=1.0,
    )
    direction = SimpleNamespace(value="long")
    position.direction = direction
    engine._register_ladder_position(SimpleNamespace(position=position))
    state = ctl.state("POS-9")
    assert state is not None
    assert state.risk_dist == pytest.approx(10.0)
    assert state.side == "long"
    assert state.original_volume == pytest.approx(1.0)


def test_register_ladder_position_bad_fields_fall_back(tmp_path, monkeypatch):
    engine, _feed, _closes = _build_live_engine(tmp_path, monkeypatch)
    ctl = _enable_ladder(engine)
    # missing SL → no registration, no raise (falls back to F1 geometry)
    engine._register_ladder_position(SimpleNamespace(position=SimpleNamespace(
        position_id="POS-1", entry_price=2000.0, stop_loss=None, volume=1.0,
        direction=SimpleNamespace(value="long"),
    )))
    assert not ctl.is_managed("POS-1")
    # zero risk distance → not registered
    engine._register_ladder_position(SimpleNamespace(position=SimpleNamespace(
        position_id="POS-2", entry_price=2000.0, stop_loss=2000.0, volume=1.0,
        direction=SimpleNamespace(value="long"),
    )))
    assert not ctl.is_managed("POS-2")


def test_engine_modules_expose_ladder_close_constant():
    assert engine_mod.CLOSE_TERMINAL == "terminal"
