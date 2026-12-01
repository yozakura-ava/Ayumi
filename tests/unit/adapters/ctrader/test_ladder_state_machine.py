"""Card 7ca2d6d2 — scaled-exit ladder state machine (L2), unit tests.

Pure decision-surface tests (design report §2.3/§2.4/§5.2 L2): fixture
positions, staged-exit assertions. No broker, no engine, no IO.
"""

from __future__ import annotations

import pytest

from adapters.ctrader.ladder import (
    CLOSE_PARTIAL,
    CLOSE_TERMINAL,
    CLOSE_UNKNOWN_VOLUME,
    L1_OWNER_CONFIG,
    L2_DEFAULT_CONFIG,
    PAIRED_CELL_L2,
    LadderConfig,
    LadderController,
    LadderRung,
    LadderState,
    ReachGateShadow,
    classify_close,
    evaluate_rung,
    price_at_r,
    round_slice_volume,
    unrealized_r,
)


def make_state(**kw):
    """Fixture long position: entry 2000.0, SL 1990.0 → risk_dist 10.0,
    volume 1.0. L2 rung1 fires at fillable ≥ 2005.0."""
    defaults = dict(
        position_id="POS-1",
        entry_price=2000.0,
        risk_dist=10.0,
        side="long",
        original_volume=1.0,
        remaining_volume=1.0,
    )
    defaults.update(kw)
    return LadderState(**defaults)


# ── L2 config matches the approved design (§5.2) ──────────────────────────

def test_l2_default_config_matches_design():
    cfg = L2_DEFAULT_CONFIG
    assert cfg.name == "L2"
    assert cfg.far_tp_r == 3.0
    assert cfg.rungs[0].trigger_r == 0.5
    assert cfg.rungs[0].close_pct == 0.50
    assert cfg.rungs[0].sl_r == 0.0  # SL → entry
    assert cfg.rungs[1].trigger_r == 1.0
    assert cfg.rungs[1].close_pct == 0.25
    assert cfg.rungs[1].sl_r == 0.5  # SL → rung1 level


def test_l1_owner_config_matches_design():
    cfg = L1_OWNER_CONFIG
    assert [(r.trigger_r, r.close_pct, r.sl_r) for r in cfg.rungs] == [
        (1.0, 0.50, 0.0), (3.0, 0.25, 1.0),
    ]
    assert cfg.far_tp_r == 5.0


def test_config_rejects_overcommitted_rungs():
    with pytest.raises(ValueError):
        LadderConfig(name="bad", rungs=(
            LadderRung(1.0, 0.7, 0.0), LadderRung(2.0, 0.7, 0.5),
        ), far_tp_r=3.0)


# ── Geometry ───────────────────────────────────────────────────────────────

def test_price_at_r_long_and_short():
    assert price_at_r(2000.0, 10.0, "long", 0.5) == pytest.approx(2005.0)
    assert price_at_r(2000.0, 10.0, "long", 3.0) == pytest.approx(2030.0)
    assert price_at_r(2000.0, 10.0, "short", 0.5) == pytest.approx(1995.0)
    with pytest.raises(ValueError):
        price_at_r(2000.0, 0.0, "long", 1.0)


def test_unrealized_r_uses_fillable_price():
    assert unrealized_r(2000.0, 10.0, "long", 2007.5) == pytest.approx(0.75)
    assert unrealized_r(2000.0, 10.0, "short", 1997.5) == pytest.approx(0.25)
    with pytest.raises(ValueError):
        unrealized_r(2000.0, -1.0, "long", 2001.0)


def test_round_slice_volume_rounds_down_to_lot_steps():
    assert round_slice_volume(0.514, 0.01) == pytest.approx(0.51)
    assert round_slice_volume(0.01, 0.01) == pytest.approx(0.01)
    assert round_slice_volume(0.004, 0.01) == pytest.approx(0.0)
    assert round_slice_volume(0.2499, 0.01) == pytest.approx(0.24)


# ── Staged-exit evaluation (L2 defaults, long fixture) ─────────────────────

def test_no_rung_below_first_trigger():
    order = evaluate_rung(L2_DEFAULT_CONFIG, make_state(), bid=2004.99, ask=2005.49)
    assert order is None


def test_rung1_fires_50pct_slice_sl_to_entry():
    state = make_state()
    order = evaluate_rung(L2_DEFAULT_CONFIG, state, bid=2005.0, ask=2005.5)
    assert order is not None
    assert order.rung_index == 0
    assert order.volume == pytest.approx(0.50)  # 50% of original 1.0
    assert order.close_reason == "ladder_rung_1"
    assert order.sl_target == pytest.approx(2000.0)  # SL → entry (0R)
    assert order.far_tp == pytest.approx(2030.0)  # far TP at 3R


def test_rung2_fires_after_rung1_with_moved_sl():
    state = make_state()
    state.rungs_fired.add(0)
    state.remaining_volume = 0.5
    order = evaluate_rung(L2_DEFAULT_CONFIG, state, bid=2010.0, ask=2010.5)
    assert order is not None
    assert order.rung_index == 1
    assert order.volume == pytest.approx(0.25)  # 25% of ORIGINAL volume
    assert order.sl_target == pytest.approx(2005.0)  # SL → rung1 level (+0.5R)


def test_rung1_idempotent_refire_is_noop():
    state = make_state()
    state.rungs_fired.add(0)
    # below rung2 trigger: nothing to do, rung1 never re-fires
    assert evaluate_rung(L2_DEFAULT_CONFIG, state, bid=2006.0, ask=2006.5) is None


def test_rungs_are_ordered_lower_unfired_rung_blocks():
    """rung2 price reached but rung1 unfired → rung1 fires first (lowest
    unfired rung semantics, design §2.3 step 2)."""
    state = make_state()
    order = evaluate_rung(L2_DEFAULT_CONFIG, state, bid=2011.0, ask=2011.5)
    assert order.rung_index == 0


def test_spread_over_threshold_defers_without_state_change():
    cfg = LadderConfig(
        name="L2-spread", rungs=L2_DEFAULT_CONFIG.rungs, far_tp_r=3.0,
        spread_max=0.4,
    )
    state = make_state()
    # bid 2005.0 / ask 2005.6 → spread 0.6 > 0.4
    assert evaluate_rung(cfg, state, bid=2005.0, ask=2005.6) is None
    assert state.rungs_fired == set()
    # tighter spread same R → fires
    assert evaluate_rung(cfg, state, bid=2005.0, ask=2005.3) is not None


def test_sublot_slice_merges_forward_on_middle_rung():
    """Small volume: rung1's 50% slice rounds below min lot → merged into
    rung2 (design §2.4 default), keeping percentages honest."""
    cfg = LadderConfig(
        name="small", rungs=(
            LadderRung(0.5, 0.10, 0.0),  # 10% of 0.04 = 0.004 < 0.01 min lot
            LadderRung(1.0, 0.25, 0.5),
        ), far_tp_r=3.0,
    )
    state = make_state(original_volume=0.04, remaining_volume=0.04)
    order = evaluate_rung(cfg, state, bid=2005.0, ask=2005.5)
    assert order is None
    assert state.carried_pct == pytest.approx(0.10)
    assert 0 in state.rungs_fired  # consumed without a slice
    # rung2 now closes 25% + 10% carried = 35% → 0.014 → rounds to 0.01
    order = evaluate_rung(cfg, state, bid=2010.0, ask=2010.5)
    assert order is not None
    assert order.volume == pytest.approx(0.01)


def test_final_rung_sublot_closes_full_remainder_min_lot_guard():
    cfg = LadderConfig(
        name="tail", rungs=(LadderRung(0.5, 0.10, 0.0),), far_tp_r=3.0,
    )
    state = make_state(original_volume=0.04, remaining_volume=0.04)
    order = evaluate_rung(cfg, state, bid=2005.0, ask=2005.5)
    assert order is not None
    assert order.volume == pytest.approx(0.04)  # full remainder (min-lot guard)


def test_short_side_math():
    state = make_state(side="short", entry_price=2000.0, risk_dist=10.0)
    # short exits fill at ask; ask ≤ 1995.0 → R ≥ 0.5
    order = evaluate_rung(L2_DEFAULT_CONFIG, state, bid=1994.0, ask=1994.6)
    assert order is not None
    assert order.rung_index == 0
    assert order.volume == pytest.approx(0.50)
    assert order.sl_target == pytest.approx(2000.0)
    assert order.far_tp == pytest.approx(1970.0)


def test_no_evaluation_after_full_consumption():
    state = make_state(remaining_volume=0.0)
    assert evaluate_rung(L2_DEFAULT_CONFIG, state, bid=2010.0, ask=2010.5) is None


# ── Close classifier (§4.2) ────────────────────────────────────────────────

def test_classify_close_matrix():
    assert classify_close(0.5, 1.0) == CLOSE_PARTIAL
    assert classify_close(0.999999, 1.0) == CLOSE_PARTIAL
    assert classify_close(1.0, 1.0) == CLOSE_TERMINAL
    assert classify_close(1.5, 1.0) == CLOSE_TERMINAL
    assert classify_close(None, 1.0) == CLOSE_UNKNOWN_VOLUME
    assert classify_close(0.0, 1.0) == CLOSE_UNKNOWN_VOLUME
    assert classify_close(0.5, 0.0) == CLOSE_UNKNOWN_VOLUME


# ── Controller: slice → confirm → amend lifecycle ──────────────────────────

def test_controller_full_lifecycle_with_fakes():
    closes: list[tuple[str, float]] = []
    amends: list[tuple[str, float, float]] = []
    telemetry: list[dict] = []
    ctl = LadderController(
        L2_DEFAULT_CONFIG,
        lambda pid, vol: closes.append((pid, vol)) or True,
        lambda pid, sl, tp: amends.append((pid, sl, tp)) or True,
        telemetry=telemetry.append,
    )
    ctl.register("POS-1", 2000.0, 10.0, "long", 1.0)
    assert ctl.is_managed("POS-1") is True
    assert ctl.is_managed("POS-2") is False

    # tick below trigger → nothing
    assert ctl.on_tick({"POS-1": (2004.0, 2004.5)}) == []
    assert closes == [] and amends == []

    # rung1 reached → slice sent, amend queued (sent in same drive pass:
    # the amend fires only on the NEXT tick per design §2.3 retry lane)
    orders = ctl.on_tick({"POS-1": (2005.0, 2005.5)})
    assert len(orders) == 1
    assert closes == [("POS-1", 0.5)]
    assert amends == []  # amend waits for the next tick
    state = ctl.state("POS-1")
    assert state.pending_slice["volume"] == pytest.approx(0.5)
    # FAIL-CLOSED (card 42c968e7 phase 2d): the amend NO LONGER pre-arms at
    # send time — it arms only on close confirmation below (supersedes the
    # old send-time amend behaviour).
    assert state.pending_amend is None

    # close event confirms the slice → PARTIAL verdict, remaining 0.5
    verdict = ctl.resolve_close("POS-1", 0.5)
    assert verdict["kind"] == CLOSE_PARTIAL
    assert verdict["slice_volume"] == pytest.approx(0.5)
    assert state.remaining_volume == pytest.approx(0.5)
    assert state.pending_slice is None
    assert 0 in state.rungs_fired

    # next tick: amend fires (SL→entry), rung NOT re-sliced
    orders = ctl.on_tick({"POS-1": (2005.1, 2005.6)})
    assert orders == []
    assert amends == [("POS-1", 2000.0, 2030.0)]
    assert state.sl_r == pytest.approx(0.0)
    assert state.pending_amend is None
    # and rung1 stays fired — no duplicate slice on continued ticks
    ctl.on_tick({"POS-1": (2006.0, 2006.5)})
    assert len(closes) == 1

    # rung2: slice + amend to +0.5R
    ctl.on_tick({"POS-1": (2010.0, 2010.5)})
    assert closes[-1] == ("POS-1", 0.25)
    ctl.resolve_close("POS-1", 0.25)
    ctl.on_tick({"POS-1": (2010.1, 2010.6)})
    assert amends[-1] == ("POS-1", 2005.0, 2030.0)

    # final SL hit on the tail → TERMINAL, state dropped
    verdict = ctl.resolve_close("POS-1", None)  # wire carries no volume
    assert verdict["kind"] == CLOSE_TERMINAL
    assert not ctl.is_managed("POS-1")

    # telemetry rows landed for every step (R4 zero-tolerance surface)
    events = [row["event"] for row in telemetry]
    assert events.count("slice_sent") == 2
    assert events.count("slice_confirmed") == 2
    assert events.count("sl_amend_ok") == 2
    assert events[-1] == "terminal_close"


def test_controller_amend_failure_retries_next_tick_without_reslice():
    amend_ok = {"flag": False}
    amends: list[tuple] = []
    ctl = LadderController(
        L2_DEFAULT_CONFIG,
        lambda pid, vol: True,
        lambda pid, sl, tp: amend_ok["flag"] or (amends.append((pid, sl, tp)) or False),
    )
    ctl.register("POS-1", 2000.0, 10.0, "long", 1.0)
    ctl.on_tick({"POS-1": (2005.0, 2005.5)})
    ctl.resolve_close("POS-1", 0.5)
    # amend fails (returns False) → pending stays, no crash
    ctl.on_tick({"POS-1": (2005.1, 2005.6)})
    state = ctl.state("POS-1")
    assert state.pending_amend is not None
    assert state.sl_r is None
    # still pending → rung1 NOT re-fired (idempotency preserved)
    ctl.on_tick({"POS-1": (2005.2, 2005.7)})
    assert state.pending_slice is None
    # amend succeeds now
    amend_ok["flag"] = True
    ctl.on_tick({"POS-1": (2005.3, 2005.8)})
    assert state.pending_amend is None
    assert state.sl_r == pytest.approx(0.0)


def test_controller_slice_send_failure_no_state_change():
    ctl = LadderController(L2_DEFAULT_CONFIG, lambda pid, vol: False, None)
    ctl.register("POS-1", 2000.0, 10.0, "long", 1.0)
    # phase 2d: the attempted order is RETURNED as classification signal
    # (documented NOT-a-fill); the safety contract below is the state
    # staying untouched.
    assert len(ctl.on_tick({"POS-1": (2005.0, 2005.5)})) == 1
    state = ctl.state("POS-1")
    assert state.pending_slice is None
    assert state.pending_amend is None
    assert state.rungs_fired == set()
    assert state.remaining_volume == pytest.approx(1.0)


def test_controller_executorless_classifies_only():
    """Without executors (not certified) the controller sends nothing but
    still classifies close events (engine paper-mode contract)."""
    ctl = LadderController(L2_DEFAULT_CONFIG, None, None)
    ctl.register("POS-1", 2000.0, 10.0, "long", 1.0)
    # phase 2d: attempted order returned (classification signal), nothing sent
    assert len(ctl.on_tick({"POS-1": (2010.0, 2010.5)})) == 1
    # unsolicited partial close tracked, no slot release mid-trade
    verdict = ctl.resolve_close("POS-1", 0.5)
    assert verdict["kind"] == CLOSE_PARTIAL
    assert ctl.state("POS-1").remaining_volume == pytest.approx(0.5)
    verdict = ctl.resolve_close("POS-1", 0.5)
    assert verdict["kind"] == CLOSE_TERMINAL
    assert not ctl.is_managed("POS-1")


def test_controller_unmanaged_close_is_terminal_passthrough():
    ctl = LadderController(L2_DEFAULT_CONFIG, None, None)
    verdict = ctl.resolve_close("OTHER", None)
    assert verdict["kind"] == CLOSE_TERMINAL
    assert verdict["managed"] is False


def test_controller_register_rejects_bad_side():
    ctl = LadderController(L2_DEFAULT_CONFIG, None, None)
    with pytest.raises(ValueError):
        ctl.register("POS-1", 2000.0, 10.0, "sideways", 1.0)


# ── Paired cell + shadow reach gate (§6/§7) ────────────────────────────────

def test_paired_cell_l2_spec():
    assert PAIRED_CELL_L2["cell"] == "V-L2"
    assert PAIRED_CELL_L2["baseline"] is None  # F1 family untouched
    assert PAIRED_CELL_L2["variant"] is L2_DEFAULT_CONFIG
    assert PAIRED_CELL_L2["gate"]["min_trades"] == 30
    assert PAIRED_CELL_L2["gate"]["min_delta_r"] == pytest.approx(0.10)


def test_reach_gate_shadow_never_gates():
    gate = ReachGateShadow(rung_r=2.0, expected_r_bar=0.10)
    assert gate.observe_entry({"session": "ny_am"}, 0.436) == "would_take"
    assert gate.observe_entry({"session": "london"}, 0.04) == "would_skip"
    assert gate.observe_entry({"session": "?"}, None) == "shadow_no_model"
    s = gate.summary()
    assert s["shadow"] is True and s["n"] == 3
    assert s["would_take"] == 1 and s["would_skip"] == 1


def test_reach_gate_sink_failure_contained():
    def bad_sink(row):
        raise RuntimeError("sink down")

    gate = ReachGateShadow(sink=bad_sink)
    # must not raise — telemetry never gates
    assert gate.observe_entry({"x": 1}, 0.9) == "would_take"
