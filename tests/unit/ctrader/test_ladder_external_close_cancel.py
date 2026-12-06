"""Ladder EXTERNAL-CLOSE slice-cancel tests (card ee800b5a).

T0 sequence reproduced: a rung slice close is sent and ACCEPTED (pending
leg in flight), then volume truth shows live=0 with a PARTIAL pending
slice — an external full close. The ladder must:
  1. drop the state in the same tick it cancels the in-flight pending
     slice close (pending_slice_close_cancelled telemetry), and
  2. issue ZERO close_position calls for that position from that tick on —
     no wasted IPC, no 'LADDER slice close FAILED' CRITICAL path — even
     if the drive somehow re-arms the same (position, rung) leg.
Counter-test: a REAL slice close for a genuinely OPEN position still
fires (closer called) and still fails closed when the broker refuses
(closer returns False → leg rolled back, fail-closed CRITICAL logged).
"""

from __future__ import annotations

import logging
from typing import Callable

import pytest

from forex_bot.adapters.ctrader.ladder import (
    L2_DEFAULT_CONFIG,
    LadderConfig,
    LadderController,
)


class Rig:
    """Minimal ladder rig: fake slice closer + volume-truth accessor."""

    def __init__(self, config: LadderConfig | None = None) -> None:
        self.slices: list[tuple[str, float, str | None]] = []
        self.amends: list[tuple[str, float, float]] = []
        self.live_volumes: dict[str, float | None] = {}
        self.telemetry: list[dict] = []
        self.closer_refusals = 0  # count of broker-refused (False) sends

        def closer(pid, vol, symbol=None):
            self.slices.append((str(pid), float(vol), symbol))
            if self.closer_refusals > 0:
                self.closer_refusals -= 1
                return False  # broker refuses (e.g. 'position not found')
            return True

        def amender(pid, sl, tp):
            self.amends.append((str(pid), float(sl), float(tp)))
            return True

        def accessor(pid):
            vol = self.live_volumes.get(str(pid), "__missing__")
            if vol == "__missing__" or vol is None:
                return None
            return float(vol)

        self.controller = LadderController(
            config or L2_DEFAULT_CONFIG, closer, amender,
            positions_accessor=accessor,
            telemetry=lambda row: self.telemetry.append(dict(row)),
        )

    def register(self, pid="1001", entry=100.0, sl=99.0, side="long", vol=1.0):
        self.controller.register(pid, entry, abs(entry - sl), side, vol,
                                 symbol="XAUUSD")
        self.live_volumes.setdefault(str(pid), float(vol))


def _telemetry_events(rig: Rig, event: str) -> list[dict]:
    return [r for r in rig.telemetry if r.get("event") == event]


# ── T0: external full close with a partial pending slice ──────────────────


def test_external_close_cancels_pending_slice_zero_close_calls(caplog):
    rig = Rig()
    rig.register(vol=1.0)
    # Tick 1: rung 1 fires — slice close sent + accepted (leg in flight).
    orders = rig.controller.on_tick({"1001": (100.5, 100.6)})  # +0.5R
    assert len(orders) == 1
    assert len(rig.slices) == 1  # the legitimate in-flight send
    st = rig.controller.state("1001")
    assert st.pending_slice is not None

    # T0: volume truth 0.0 with a PARTIAL pending slice (0.5 < 1.0) —
    # external full close broker-side.
    rig.live_volumes["1001"] = 0.0
    with caplog.at_level(logging.INFO,
                         logger="forex_bot.adapters.ctrader.ladder"):
        out = rig.controller.on_tick({"1001": (100.5, 100.6)})

    # State dropped; pending leg cancelled in the SAME tick.
    assert out == []
    assert rig.controller.state("1001") is None
    cancels = _telemetry_events(rig, "pending_slice_close_cancelled")
    assert len(cancels) == 1
    assert cancels[0]["position_id"] == "1001"
    assert cancels[0]["rung"] == 1
    assert any("CANCELLED" in r.message for r in caplog.records)
    # NO wasted close_position: closer was called exactly ONCE (the
    # original in-flight send) — no post-drop attempt, no retry.
    assert len(rig.slices) == 1
    # NO 'LADDER slice close FAILED' CRITICAL path.
    assert not any("slice close FAILED" in r.message for r in caplog.records)
    # No amend armed for the dead position.
    assert len(rig.amends) == 0

    # Later ticks (e.g. restored state re-driving the same leg) must not
    # produce any further close_position call either.
    caplog.clear()
    with caplog.at_level(logging.INFO,
                         logger="forex_bot.adapters.ctrader.ladder"):
        rig.controller.on_tick({"1001": (101.1, 101.2)})
    assert len(rig.slices) == 1
    assert not any("slice close FAILED" in r.message for r in caplog.records)


def test_cancelled_leg_blocks_same_pid_rung_refire(caplog):
    """If the same (position, rung) leg somehow re-arms (restore / stale
    path), the send is hard-blocked — zero close_position calls."""
    rig = Rig()
    rig.register(vol=1.0)
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert len(rig.slices) == 1
    rig.live_volumes["1001"] = 0.0
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert rig.controller.state("1001") is None
    assert ("1001", 0) in rig.controller._cancelled_slice_legs

    # Simulate a restored/re-registered state for the SAME pid and drive
    # the same rung: the cancelled-leg gate must block the send.
    rig.controller.register("1001", 100.0, 1.0, "long", 1.0, symbol="XAUUSD")
    with caplog.at_level(logging.INFO,
                         logger="forex_bot.adapters.ctrader.ladder"):
        out = rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert out == []
    assert len(rig.slices) == 1, "cancelled leg must never reach the closer"
    blocks = _telemetry_events(rig, "slice_send_blocked_cancelled")
    assert len(blocks) == 1 and blocks[0]["rung"] == 1
    assert any("BLOCKED" in r.message for r in caplog.records)


# ── Counter-test: real slice close for an OPEN position still fires ───────


def test_real_slice_open_position_still_fires_and_fails_closed(caplog):
    rig = Rig()
    rig.register(vol=1.0)
    # Open position, rung reached → slice close STILL fires.
    orders = rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert len(orders) == 1
    assert len(rig.slices) == 1
    assert rig.controller.state("1001").pending_slice is not None
    # No cancel telemetry for a genuinely open position.
    assert _telemetry_events(rig, "pending_slice_close_cancelled") == []

    # Broker REFUSES a REAL slice close on a fresh rung (fail-closed
    # semantics preserved): position 1002 reaches rung 1 with the refusal
    # armed — the send STILL fires (real close, genuinely open position),
    # fails closed (leg rolled back, rung unfired, fail-closed CRITICAL).
    rig.register(pid="1002")
    rig.closer_refusals = 1
    caplog.clear()
    with caplog.at_level(logging.CRITICAL,
                         logger="forex_bot.adapters.ctrader.ladder"):
        out = rig.controller.on_tick({"1002": (100.5, 100.6)})
    assert len(rig.slices) == 2  # the real close WAS attempted (1002)
    st2 = rig.controller.state("1002")
    assert st2 is not None  # open position: state kept
    assert st2.pending_slice is None  # send failed → leg rolled back
    assert 0 not in st2.rungs_fired  # rung stays unfired (fail-closed)
    assert any("slice close FAILED" in r.message for r in caplog.records)
    assert any(r.get("position_id") == "1002"
               for r in _telemetry_events(rig, "slice_send_failed"))
    # A refused REAL close does NOT poison the cancel registry.
    assert ("1002", 0) not in rig.controller._cancelled_slice_legs

    # Retry next tick (refusal cleared) → the real slice fires again.
    caplog.clear()
    rig.controller.on_tick({"1002": (100.5, 100.6)})
    assert len(rig.slices) == 3
    assert rig.controller.state("1002").pending_slice is not None
