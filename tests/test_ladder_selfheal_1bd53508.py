"""Card 1bd53508 (Phase 7 ladder self-heal, council-amended rules).

Covers:
  R1(a) reconcile_volumes absent-pid drop: full coverage + minutes-scale
        absence bound (persisted first_absent_ts); partial coverage keeps
        state; idempotent across restarts.
  R1(b) per-tick stale pending_slice gate: unchanged real volume truth
        past LADDER_PENDING_SLICE_TIMEOUT_S on TWO consecutive reads
        spanning LADDER_PENDING_RESEND_SPAN_S clears the leg WITHOUT
        marking the rung fired; the re-sent leg is tagged re_send=True /
        source='age_out_verified'; a re_send leg aging out again hits the
        HARD CAP (needs_verification, never cleared); unavailable truth
        keeps pending fail-closed; all tracking persisted (restart
        idempotency).

Live-state restart test restores the actual live ladder_state.json
snapshot (tests/fixtures/p7/ladder_state_live.json, copied READ-ONLY from
data/rsi_v2/live/ladder_state.json).
"""

from __future__ import annotations

import json
import os

import pytest

from forex_bot.adapters.ctrader.ladder import (
    LADDER_ABSENT_DROP_BOUND_S,
    LADDER_PENDING_RESEND_SPAN_S,
    LADDER_PENDING_SLICE_TIMEOUT_S,
    L2_DEFAULT_CONFIG,
    LadderController,
)

FIXTURE = os.path.join(
    os.path.dirname(__file__), "fixtures", "p7", "ladder_state_live.json"
)


class FakeClock:
    def __init__(self, t0: float = 1_000_000.0):
        self.t = t0

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def _make_controller(clock, accessor, *, closer_ok=True, amend_ok=True):
    closer_calls: list[tuple] = []

    def closer(pid, vol, symbol=None):
        closer_calls.append((pid, vol, symbol))
        return closer_ok

    def amender(pid, sl, tp):
        return amend_ok

    ctrl = LadderController(
        L2_DEFAULT_CONFIG,
        closer,
        amender,
        positions_accessor=(lambda pid: accessor.get(str(pid))),
        time_fn=clock,
    )
    ctrl.closer_calls = closer_calls  # type: ignore[attr-defined]
    return ctrl


def _load_live_snapshots() -> list[dict]:
    with open(FIXTURE) as f:
        return json.load(f)["snapshots"]


class TestLiveRestartR1:
    """Restore the LIVE ladder state, feed the live broker positions."""

    LIVE_POSITIONS = {"308275571": 0.01, "308287598": 0.77}

    def _restore(self, clock, accessor):
        ctrl = _make_controller(clock, accessor, amend_ok=False)
        n = ctrl.restore(_load_live_snapshots())
        assert n == 5, "all five live snapshots must restore"
        return ctrl

    def test_absent_pids_queued_then_dropped_after_bound(self):
        clock = FakeClock()
        accessor = dict(self.LIVE_POSITIONS)
        ctrl = self._restore(clock, accessor)

        # First full-coverage reconcile: the 3 closed-at-broker pids are
        # QUEUED (first_absent_ts stamped), NOT dropped before the bound.
        ctrl.reconcile_volumes(dict(accessor), full_coverage=True)
        absent = ["308260372", "308261735", "308301044"]
        for pid in absent:
            assert ctrl.is_managed(pid), f"{pid} must be kept before bound"
            st = ctrl.state(pid)
            assert st.first_absent_ts == pytest.approx(clock.t)

        # Before the bound: still kept.
        clock.advance(LADDER_ABSENT_DROP_BOUND_S - 10.0)
        ctrl.reconcile_volumes(dict(accessor), full_coverage=True)
        for pid in absent:
            assert ctrl.is_managed(pid)

        # Past the bound (and idempotent re-stamp): dropped.
        clock.advance(11.0)
        ctrl.reconcile_volumes(dict(accessor), full_coverage=True)
        for pid in absent:
            assert not ctrl.is_managed(pid), f"{pid} must drop past bound"
        # Present pids untouched.
        assert ctrl.is_managed("308275571")
        assert ctrl.is_managed("308287598")

    def test_partial_coverage_absence_keeps_state(self):
        clock = FakeClock()
        accessor = dict(self.LIVE_POSITIONS)
        ctrl = self._restore(clock, accessor)
        # Not full coverage: absence proves nothing — state KEPT even
        # after aeons (the stamp may be tracked, but a drop requires
        # full coverage + bound).
        clock.advance(LADDER_ABSENT_DROP_BOUND_S * 10)
        ctrl.reconcile_volumes({"308275571": 0.01}, full_coverage=False)
        for pid in ("308260372", "308261735", "308301044"):
            assert ctrl.is_managed(pid)

    def test_308287598_stale_leg_clears_and_rung_refires(self):
        clock = FakeClock(t0=1_792_000_000.0)
        accessor = dict(self.LIVE_POSITIONS)
        ctrl = self._restore(clock, accessor)
        ctrl.reconcile_volumes(dict(accessor), full_coverage=True)

        snap = ctrl.state("308287598")
        sent_ts = snap.pending_slice["sent_ts"]
        assert snap.pending_slice["volume"] == pytest.approx(0.38)
        assert snap.rungs_fired == set()

        # Read 1: unchanged truth (live 0.77), aged past the timeout —
        # arms first_unchanged_over_age_ts, leg NOT yet cleared.
        clock.t = sent_ts + LADDER_PENDING_SLICE_TIMEOUT_S + 5.0
        orders = ctrl.on_tick({"308287598": (160.60, 160.60)})
        snap = ctrl.state("308287598")
        assert snap.pending_slice is not None, "span not met — stays pending"
        assert pytest.approx(
            snap.pending_slice["first_unchanged_over_age_ts"]
        ) == clock.t
        assert snap.rungs_fired == set()
        assert orders == []

        # Read 2: >=30s later, still unchanged — leg clears WITHOUT adding
        # to rungs_fired, and the rung machinery fires fresh the same tick.
        clock.advance(LADDER_PENDING_RESEND_SPAN_S + 5.0)
        orders = ctrl.on_tick({"308287598": (160.60, 160.60)})
        snap = ctrl.state("308287598")
        assert snap.rungs_fired == set(), "clear must NOT mark rung fired"
        assert snap.pending_slice is not None, "re-send leg is in flight"
        assert snap.pending_slice.get("re_send") is True
        assert snap.pending_slice.get("source") == "age_out_verified"
        assert snap.pending_slice["sent_ts"] == pytest.approx(clock.t)
        assert len(orders) == 1 and orders[0].rung_index == 0
        assert ctrl.closer_calls[-1][:2] == ("308287598", pytest.approx(0.38))

    def test_308275571_untouched(self):
        clock = FakeClock()
        accessor = dict(self.LIVE_POSITIONS)
        ctrl = self._restore(clock, accessor)
        ctrl.reconcile_volumes(dict(accessor), full_coverage=True)
        st = ctrl.state("308275571")
        amend_before = dict(st.pending_amend)
        assert st.remaining_volume == pytest.approx(0.01)
        # No ticks drive it; reconcile must not disturb it.
        ctrl.reconcile_volumes(dict(accessor), full_coverage=True)
        st = ctrl.state("308275571")
        assert st.pending_amend == amend_before
        assert st.rungs_fired == {0}
        assert st.first_absent_ts is None  # present — never absence-stamped


class TestR1bUnit:
    def _setup_leg(self, clock, accessor):
        ctrl = _make_controller(clock, accessor)
        ctrl.register("P1", entry_price=100.0, risk_dist=1.0, side="short",
                      volume=1.0, symbol="X")
        # Fire rung 0 (ask 99.4 → 0.6R >= 0.5R trigger; slice 0.5).
        orders = ctrl.on_tick({"P1": (99.4, 99.4)})
        assert len(orders) == 1
        assert ctrl.state("P1").pending_slice is not None
        return ctrl

    def test_two_read_span_clears_once_and_refires_tagged(self):
        clock = FakeClock()
        accessor = {"P1": 1.0}  # unchanged truth
        ctrl = self._setup_leg(clock, accessor)
        clock.advance(LADDER_PENDING_SLICE_TIMEOUT_S + 1.0)
        assert ctrl.on_tick({"P1": (99.4, 99.4)}) == []
        assert ctrl.state("P1").pending_slice is not None
        clock.advance(LADDER_PENDING_RESEND_SPAN_S + 1.0)
        orders = ctrl.on_tick({"P1": (99.4, 99.4)})
        assert len(orders) == 1
        st = ctrl.state("P1")
        assert st.rungs_fired == set()
        assert st.pending_slice["re_send"] is True
        assert st.pending_slice["source"] == "age_out_verified"

    def test_re_send_cap_never_clears_again(self):
        clock = FakeClock()
        accessor = {"P1": 1.0}
        ctrl = self._setup_leg(clock, accessor)
        # Age out + span → clear + re-send (tagged).
        clock.advance(LADDER_PENDING_SLICE_TIMEOUT_S + 1.0)
        ctrl.on_tick({"P1": (99.4, 99.4)})
        clock.advance(LADDER_PENDING_RESEND_SPAN_S + 1.0)
        ctrl.on_tick({"P1": (99.4, 99.4)})
        st = ctrl.state("P1")
        assert st.pending_slice.get("re_send") is True
        # HARD CAP: the re-sent leg ages out unresolved again → stays
        # pending forever, even across repeated spans.
        clock.advance(LADDER_PENDING_SLICE_TIMEOUT_S + LADDER_PENDING_RESEND_SPAN_S + 10.0)
        for _ in range(3):
            orders = ctrl.on_tick({"P1": (99.4, 99.4)})
            assert orders == []
            assert ctrl.state("P1").pending_slice is not None, "cap: never cleared"
            assert ctrl.state("P1").rungs_fired == set()

    def test_unavailable_truth_keeps_pending(self):
        clock = FakeClock()
        ctrl = self._setup_leg(clock, accessor={})  # accessor → None
        clock.advance(LADDER_PENDING_SLICE_TIMEOUT_S + LADDER_PENDING_RESEND_SPAN_S + 10.0)
        for _ in range(3):
            assert ctrl.on_tick({"P1": (99.4, 99.4)}) == []
            st = ctrl.state("P1")
            assert st.pending_slice is not None, "fail-closed: stays pending"
            assert st.rungs_fired == set()

    def test_idempotent_restore_restart_cycle(self):
        clock = FakeClock()
        accessor = {"P1": 1.0}
        ctrl = self._setup_leg(clock, accessor)
        # Arm the span on the first controller.
        clock.advance(LADDER_PENDING_SLICE_TIMEOUT_S + 1.0)
        ctrl.on_tick({"P1": (99.4, 99.4)})

        # Restart: snapshot → restore into a fresh controller. The armed
        # span rides the persisted pending dict → the very first tick past
        # the span re-clears (idempotent, no re-arm from zero).
        snaps = ctrl.snapshot()
        clock.advance(LADDER_PENDING_RESEND_SPAN_S + 1.0)
        ctrl2 = _make_controller(clock, accessor)
        assert ctrl2.restore(snaps) == 1
        orders = ctrl2.on_tick({"P1": (99.4, 99.4)})
        st = ctrl2.state("P1")
        assert st.rungs_fired == set()
        assert st.pending_slice["re_send"] is True
        assert st.pending_slice["source"] == "age_out_verified"
        assert len(orders) == 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
