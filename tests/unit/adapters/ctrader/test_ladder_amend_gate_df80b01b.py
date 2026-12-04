"""Card df80b01b — ladder trailing-amend refusal storm fix.

Pins:
  (1) PRE-SEND GATE: while the armed amend's new SL (or TP) is invalid
      against the current reference price (broker protective side), the
      ladder sends NOTHING — sl_amender call count stays 0 across the
      whole wrong-side tick series (pre-fix: one blocking IPC send per
      tick, the 2026-12-04 17k-ERROR storm shape).
  (2) INFO once per position+sl while the gate holds; DEBUG afterwards.
  (3) Untyped broker rejection (amender -> False, the live wire shape —
      no E_WRONG_SIDE on the IPC envelope) engages the back-off
      (last_amend_refused_ts) and, after AMEND_REJECT_SURRENDER_N
      consecutive rejections, SURRENDERS the armed amend (pending_amend
      cleared, CRITICAL once) — protection stays at the last accepted
      level because a refusal never moved it.
  (4) Terminal close stops amends: a resolved terminal close pops the
      state, so no amend is driven afterwards (resolve_close seam).
  (5) The wrong-side guard is NOT loosened: a typed WrongSideSLRefused
      still keeps pending_amend ARMED with the 0afb8779 back-off.

No sleeps: injectable time_fn drives all timers.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_PROJECT_ROOT / "src" / "forex_bot"))

from ctrader_broker.errors import WrongSideSLRefused  # noqa: E402
from forex_bot.adapters.ctrader.ladder import (  # noqa: E402
    AMEND_REJECT_SURRENDER_N,
    LadderConfig,
    LadderController,
    LadderRung,
)


class _Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def time(self):
        return self.now

    def advance(self, dt):
        self.now += dt


def _config():
    return LadderConfig(
        name="t",
        rungs=(LadderRung(trigger_r=1.0, close_pct=0.5, sl_r=0.0),),
        far_tp_r=2.0,
    )


def _armed_controller(clock, amender, side="long", entry=100.0, risk=1.0):
    """Controller with the rung slice closed + SL amend ARMED, driven
    through the public on_tick surface (no state poking)."""
    closer = lambda pid, vol, sym=None: True  # noqa: E731
    c = LadderController(
        _config(), closer, amender,
        time_fn=clock.time, tick_ts_fn=lambda: None,
    )
    c.register("1001", entry, risk, side, 1.0)
    # Fire the rung: price reaches trigger (entry + risk for long).
    fire = entry + risk if side == "long" else entry - risk
    assert c.on_tick({"1001": (fire, fire)}) , "rung must fire"
    # Confirm the slice via the close seam: full volume -> terminal for a
    # full close; use PARTIAL volume so the state survives with the amend
    # armed (volume 0.5 of 1.0 remaining).
    c.resolve_close("1001", 0.5)
    st = c.state("1001")
    assert st is not None and st.pending_amend is not None, "amend must be armed"
    return c


def test_gate_blocks_all_sends_when_price_on_wrong_side(caplog):
    """AC1+AC5: wrong-side series → ZERO sl_amender sends (pre-fix: one
    blocking send per tick = the storm)."""
    clock = _Clock()
    calls = []

    def amender(pid, sl, tp):
        calls.append((pid, sl, tp))
        return True

    c = _armed_controller(clock, amender, side="long", entry=100.0, risk=1.0)
    amend_sl = c.state("1001").pending_amend["sl"]
    # Price BELOW the new SL for a long = broker would refuse (SL >= ref).
    # 100 ticks, the storm shape.
    with caplog.at_level(logging.INFO, logger="forex_bot.adapters.ctrader.ladder"):
        for _ in range(100):
            c.on_tick({"1001": (amend_sl - 0.5, amend_sl - 0.5)})
    assert calls == [], f"gate must suppress all sends, got {len(calls)}"
    infos = [
        r for r in caplog.records
        if r.levelno == logging.INFO and "amend gated" in r.getMessage()
    ]
    assert len(infos) == 1, "gate hold must log INFO exactly once"


def test_gate_sends_when_price_permits():
    """Sanity: on the permitted side the amend goes through exactly once."""
    clock = _Clock()
    calls = []

    def amender(pid, sl, tp):
        calls.append((pid, sl, tp))
        return True

    c = _armed_controller(clock, amender, side="long")
    amend_sl = c.state("1001").pending_amend["sl"]
    c.on_tick({"1001": (amend_sl + 1.0, amend_sl + 1.0)})
    assert len(calls) == 1
    assert c.state("1001").pending_amend is None


def test_untyped_rejection_backoff_then_surrender():
    """AC2: False from the amender (untyped wire refusal) engages the
    back-off and surrenders after AMEND_REJECT_SURRENDER_N rejects."""
    clock = _Clock()
    calls = []

    def amender(pid, sl, tp):
        calls.append(1)
        return False  # broker refuses, untyped (adapter logged + False)

    c = _armed_controller(clock, amender, side="long")
    amend_sl = c.state("1001").pending_amend["sl"]
    ok_side = amend_sl + 1.0  # gate passes; broker rejects anyway
    for i in range(AMEND_REJECT_SURRENDER_N):
        clock.advance(61.0)  # clear the back-off timer each attempt
        c.on_tick({"1001": (ok_side, ok_side)})
        if i < AMEND_REJECT_SURRENDER_N - 1:
            assert c.state("1001").pending_amend is not None, "still armed"
    assert len(calls) == AMEND_REJECT_SURRENDER_N
    assert c.state("1001").pending_amend is None, "surrendered"
    # No further sends after surrender (no retry storm).
    clock.advance(61.0)
    c.on_tick({"1001": (ok_side, ok_side)})
    assert len(calls) == AMEND_REJECT_SURRENDER_N


def test_terminal_close_stops_amends():
    """AC4: terminal close pops the state — no amend driven afterwards
    even across the reconcile-absent gap."""
    clock = _Clock()
    calls = []

    def amender(pid, sl, tp):
        calls.append(1)
        return False

    c = _armed_controller(clock, amender, side="long")
    verdict = c.resolve_close("1001", 0.5)  # full remainder → terminal
    assert verdict["kind"] == "terminal"
    assert c.state("1001") is None
    before = len(calls)
    c.on_tick({"1001": (200.0, 200.0)})
    assert len(calls) == before, "no amend after terminal close"


def test_typed_wrong_side_refusal_still_armed_not_loosened():
    """AC3: typed WrongSideSLRefused keeps pending_amend ARMED (existing
    0afb8779 contract unchanged; guard NOT loosened)."""
    clock = _Clock()

    def amender(pid, sl, tp):
        raise WrongSideSLRefused("wrong-side sl refused")

    c = _armed_controller(clock, amender, side="long")
    amend_sl = c.state("1001").pending_amend["sl"]
    c.on_tick({"1001": (amend_sl + 1.0, amend_sl + 1.0)})
    st = c.state("1001")
    assert st is not None and st.pending_amend is not None, "armed through refusal"
    assert st.pending_amend.get("last_amend_refused_ts"), "back-off stamped"
