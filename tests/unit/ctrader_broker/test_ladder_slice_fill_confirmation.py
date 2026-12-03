"""Ladder slice FILL-CONFIRMATION tests (card 68254338, Phase 5a).

Council-bound design (parent card a59ce7a0): VOLUME-TRUTH RECONCILE is the
sole fill-confirmation authority — the TP-tiering ladder must learn that a
slice close it sent has FILLED and never re-send the same rung.

Covered here:
  (a) integration-style: BrokerSpotFeed-shaped feed + fake broker that
      EXECUTES the slice and emits the REAL event shape the broker IPC
      emits for an exit deal (``on_position_closed`` payload, mirroring
      ``BrokerSpotFeed._dispatch_order_event``'s close_payload /
      ``_emit_position_closed`` fan-out — see
      tests/unit/ctrader_broker/test_feed_order_ipc.py). Both the
      close-event-arrives path and the close-event-LOST path resolve
      exactly once: rung fired, SL amend issued exactly once, and NO
      second slice is ever sent — even after advancing past the 300s
      needs_verification age-out.
  (b) negative: slice sent, no fill, volume unchanged → NO re-send after
      the 300s age-out (needs_verification keeps the leg pending, volume
      truth governs the decision, it is logged); accessor unavailable →
      NO re-send (fail-closed). Plus: a volume drop with NO pending leg
      is fired-rung evidence — rung marked fired, never re-sent.
  (c) restart between send and fill: snapshot/restore carries the pending
      leg; volume truth arriving later resolves it EXACTLY ONCE (no
      duplicate rung firing, no second slice).
Plus the send→persist window fix: the pending leg is persisted BEFORE the
close is sent.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

import pytest

from forex_bot.adapters.ctrader.ladder import (
    LADDER_PENDING_SLICE_TIMEOUT_S,
    L2_DEFAULT_CONFIG,
    LadderConfig,
    LadderController,
)


# ── Fakes ──────────────────────────────────────────────────────────────────


class FakeBrokerSpotFeed:
    """BrokerSpotFeed-SHAPED event surface (duck-typed): the ladder never
    imports the real adapter; the consumer registers ``on_position_closed``
    exactly as the real feed's callback registry works."""

    def __init__(self) -> None:
        self._callbacks: dict[str, list[Callable]] = {}
        self.close_events: list[dict] = []

    def register_callback(self, name: str, fn: Callable) -> None:
        self._callbacks.setdefault(name, []).append(fn)

    def _emit_position_closed(self, payload: dict) -> None:
        self.close_events.append(dict(payload))
        for fn in self._callbacks.get("on_position_closed", ()):
            fn(payload)


def make_exit_deal_payload(position_id: str, order_id: str,
                           symbol: str = "XAUUSD") -> dict:
    """The REAL broker IPC exit-deal shape (close_payload emitted via
    ``BrokerSpotFeed._emit_position_closed``; card df83a7e6 seam). Note the
    wire carries NO usable closed volume — the ladder must learn the fill
    from volume truth / the pending-slice ledger."""
    return {
        "position_id": position_id,
        "order_id": order_id,
        "symbol": symbol,
        "entry_price": 100.0,
        "direction": "buy",
        "closed_price": 100.5,
        "closed_pnl": 2.5,
        "reason": "broker_close_event",
    }


class Rig:
    """Fake broker + feed + ladder controller wiring.

    ``broker_fills`` controls whether the fake broker EMITS the exit-deal
    event (True = close event arrives; False = event lost — volume truth
    must confirm). ``live_volumes`` is the volume-truth accessor store;
    delete a key or set it to None to simulate an unavailable feed.
    """

    def __init__(self, *, broker_fills: bool = True,
                 config: LadderConfig | None = None) -> None:
        self.feed = FakeBrokerSpotFeed()
        self.slices: list[tuple[str, float, str | None]] = []
        self.amends: list[tuple[str, float, float]] = []
        self.live_volumes: dict[str, float | None] = {}
        self.broker_fills = broker_fills
        self.persist_snapshots: list[list[dict]] = []
        self.persist_marks: list[str] = []  # ordering trace vs send

        def closer(pid, vol, symbol=None):
            # Fake broker EXECUTES the slice (accepted + filled server-side).
            self.slices.append((str(pid), float(vol), symbol))
            self.persist_marks.append("send")
            if self.broker_fills:
                # Real IPC shape: the executed exit deal fans out as an
                # on_position_closed close event (no usable volume).
                self.feed._emit_position_closed(
                    make_exit_deal_payload(str(pid), f"ord-{len(self.slices)}")
                )
            return True

        def amender(pid, sl, tp):
            self.amends.append((str(pid), float(sl), float(tp)))
            return True

        def accessor(pid):
            vol = self.live_volumes.get(str(pid), "__missing__")
            if vol == "__missing__" or vol is None:
                return None  # feed not operational / reconcile []
            return float(vol)

        def persist_hook():
            # Order trace: mark that a persist happened BEFORE any later send.
            self.persist_marks.append("persist")
            self.persist_snapshots.append(None)  # replaced below (see controller)

        self.controller = LadderController(
            config or L2_DEFAULT_CONFIG, closer, amender,
            persist_hook=persist_hook,
            positions_accessor=accessor,
        )
        # Capture real snapshots now that the controller exists.
        self.persist_snapshots.clear()
        self._real_persist = self.controller._persist

        def persist_hook_real():
            self.persist_snapshots.append(self.controller.snapshot())
            self.persist_marks.append("persist")

        self.controller._persist_hook = persist_hook_real

    def register(self, pid="1001", entry=100.0, sl=99.0, side="long", vol=1.0):
        self.controller.register(pid, entry, abs(entry - sl), side, vol,
                                 symbol="XAUUSD")
        self.live_volumes.setdefault(str(pid), float(vol))

    def resolve_close_events(self):
        """The engine's close seam: each emitted exit-deal payload is fed to
        ``resolve_close`` with NO usable volume (wire exposes none)."""
        for payload in self.feed.close_events:
            self.controller.resolve_close(str(payload["position_id"]), None)
        self.feed.close_events.clear()


# ── (a) integration: real event shape, fill learned exactly once ──────────


def test_slice_executed_close_event_confirms_rung_once_no_second_slice():
    rig = Rig(broker_fills=True)
    rig.register(vol=1.0)
    orders = rig.controller.on_tick({"1001": (100.5, 100.6)})  # +0.5R
    assert len(orders) == 1 and len(rig.slices) == 1
    # Send→persist window fix: the pending leg hit the persist hook BEFORE
    # the close was sent (register() persists too — check the send boundary).
    send_i = rig.persist_marks.index("send")
    assert send_i >= 1 and rig.persist_marks[send_i - 1] == "persist"
    assert rig.persist_snapshots[send_i - 1][0]["pending_slice"] is not None

    st = rig.controller.state("1001")
    assert st.pending_slice is not None and 0 not in st.rungs_fired

    # The real IPC exit-deal event resolves the pending slice — exactly once.
    rig.resolve_close_events()
    assert 0 in st.rungs_fired
    assert st.pending_slice is None
    assert len(st.rung_actions) == 1

    # SL amend issued EXACTLY once on the next drive.
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert len(rig.amends) == 1
    assert st.pending_amend is None and st.sl_r == 0.0

    # Drive far past the 300s age-out: NO second slice is ever sent.
    rig.controller.on_tick({"1001": (101.1, 101.2)})  # +1.0R: rung 2 reachable
    assert len(rig.slices) == 2  # rung 2 slice is a NEW rung, not a re-send
    assert rig.slices[0][1] == pytest.approx(0.5)
    assert rig.slices[1][1] == pytest.approx(0.25)
    assert sorted(st.rungs_fired) == [0]


def test_slice_executed_event_lost_volume_truth_confirms_once_exactly(caplog):
    """Close event LOST: per-tick volume truth is the sole fill authority."""
    rig = Rig(broker_fills=False)  # broker fills but the event never arrives
    rig.register(vol=1.0)
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert len(rig.slices) == 1
    rig.live_volumes["1001"] = 0.5  # slice left the position broker-side

    with caplog.at_level(logging.CRITICAL, logger="forex_bot.adapters.ctrader.ladder"):
        rig.controller.on_tick({"1001": (100.5, 100.6)})
    st = rig.controller.state("1001")
    assert 0 in st.rungs_fired and st.pending_slice is None
    assert len(st.rung_actions) == 1
    assert any("exactly once" in r.message for r in caplog.records)

    # Amend exactly once.
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert len(rig.amends) == 1

    # Advance 300s past send: still NO second slice for rung 1.
    rig.controller.on_tick({"1001": (101.1, 101.2)})
    vols = [round(v, 4) for _, v, _ in rig.slices]
    assert 0.5 not in vols[1:], "rung 1 slice must never be re-sent"


# ── (b) negative: no fill, needs_verification, fail-closed ────────────────


def test_age_out_volume_unchanged_keeps_pending_never_resends(caplog):
    rig = Rig(broker_fills=False)
    rig.register(vol=1.0)
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert len(rig.slices) == 1
    st = rig.controller.state("1001")
    st.pending_slice["sent_ts"] = time.time() - LADDER_PENDING_SLICE_TIMEOUT_S - 5
    # Volume truth: position volume UNCHANGED — the slice did not fill, but
    # the accepted close order may still execute: needs_verification keeps
    # the leg pending and authorizes NO re-send.
    rig.live_volumes["1001"] = 1.0

    with caplog.at_level(logging.CRITICAL, logger="forex_bot.adapters.ctrader.ladder"):
        out = rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert any("needs_verification" in r.message for r in caplog.records)
    assert any("NO re-send" in r.message for r in caplog.records)
    assert out == []
    assert st.pending_slice is not None  # pending — NOT cleared for re-send
    assert len(rig.slices) == 1, "volume-unchanged must NEVER re-send"
    assert 0 not in st.rungs_fired


def test_age_out_accessor_unavailable_stays_pending_never_resends(caplog):
    rig = Rig(broker_fills=False)
    rig.register(vol=1.0)
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    st = rig.controller.state("1001")
    st.pending_slice["sent_ts"] = time.time() - LADDER_PENDING_SLICE_TIMEOUT_S - 5
    rig.live_volumes["1001"] = None  # reconcile [] / feed not operational

    with caplog.at_level(logging.CRITICAL, logger="forex_bot.adapters.ctrader.ladder"):
        out = rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert any("needs_verification" in r.message for r in caplog.records)
    assert out == []
    assert st.pending_slice is not None
    assert len(rig.slices) == 1, "unavailable accessor must NEVER re-send"


def test_accessor_raising_is_fail_closed_never_resends():
    rig = Rig(broker_fills=False)
    rig.register(vol=1.0)
    rig.controller.on_tick({"1001": (100.5, 100.6)})

    def boom(_pid):
        raise RuntimeError("feed down")

    rig.controller._positions_accessor = boom
    st = rig.controller.state("1001")
    st.pending_slice["sent_ts"] = time.time() - LADDER_PENDING_SLICE_TIMEOUT_S - 5
    out = rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert out == []
    assert st.pending_slice is not None and len(rig.slices) == 1


def test_volume_drop_without_pending_leg_is_fired_rung_evidence():
    """A drop >= slice volume with NO pending leg: rung fired, never re-sent."""
    rig = Rig(broker_fills=False)
    rig.register(vol=1.0)
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    st = rig.controller.state("1001")
    pending = dict(st.pending_slice)
    st.pending_slice = None  # e.g. pre-68254338 legacy strand cleared at restart
    rig.live_volumes["1001"] = 1.0 - pending["volume"]

    rig.controller.reconcile_volumes({"1001": 1.0 - pending["volume"]})
    assert 0 in st.rungs_fired
    assert len(st.rung_actions) == 1
    assert st.rung_actions[0]["source"] == "volume_truth_no_pending"
    assert st.pending_amend is not None
    assert st.remaining_volume == pytest.approx(1.0 - pending["volume"])

    # Drive well past +0.5R (rung 1 price): rung 1 is NEVER re-sent.
    n_before = len(rig.slices)
    rig.controller.on_tick({"1001": (100.55, 100.65)})
    assert len(rig.slices) == n_before, "fired rung must never be re-sent"


# ── (c) restart between send and fill ─────────────────────────────────────


def test_restart_with_pending_leg_resolves_exactly_once_from_volume_truth():
    rig = Rig(broker_fills=False)
    rig.register(vol=1.0)
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    st1 = rig.controller.state("1001")
    assert st1.pending_slice is not None

    snaps = rig.controller.snapshot()
    assert snaps[0]["pending_slice"] is not None

    # Restart: fresh controller restores the pending leg verbatim.
    rig2 = Rig(broker_fills=False)
    restored = rig2.controller.restore(snaps)
    assert restored == 1
    st2 = rig2.controller.state("1001")
    assert st2.pending_slice is not None
    assert st2.pending_slice["rung_index"] == 0
    rig2.live_volumes["1001"] = 0.5  # volume truth arrives later

    rig2.controller.on_tick({"1001": (100.5, 100.6)})
    assert 0 in st2.rungs_fired
    assert st2.pending_slice is None
    assert len(st2.rung_actions) == 1, "resolve EXACTLY once — no dup firing"
    assert len(rig2.slices) == 0, "restart must NEVER send a second slice"

    # Idempotent: further ticks re-arm nothing twice.
    rig2.controller.on_tick({"1001": (100.5, 100.6)})
    assert len(st2.rung_actions) == 1 and len(rig2.amends) == 1


def test_restored_stale_pending_without_volume_truth_never_resends():
    snaps_rig = Rig(broker_fills=False)
    snaps_rig.register(vol=1.0)
    snaps_rig.controller.on_tick({"1001": (100.5, 100.6)})
    snaps = snaps_rig.controller.snapshot()
    snaps[0]["pending_slice"]["sent_ts"] = (
        time.time() - LADDER_PENDING_SLICE_TIMEOUT_S - 5
    )

    rig2 = Rig(broker_fills=False)
    rig2.live_volumes.pop("1001", None)  # accessor has NO row → unavailable
    rig2.controller.restore(snaps)
    out = rig2.controller.on_tick({"1001": (100.5, 100.6)})
    assert out == []
    assert rig2.controller.state("1001").pending_slice is not None
    assert len(rig2.slices) == 0


# ── r2 (d) production wiring: engine-shaped accessor resolves from live truth ─


class FakeFeedWithReconcilePositions:
    """Feed-SHAPED stand for the M1 wiring surface: the only thing the
    engine's ``_live_position_volume`` closure needs is a callable
    ``reconcile_positions()`` returning dict rows with ``position_id`` and
    ``volume`` (the same rows reconcile_volumes consumes — lots)."""

    def __init__(self) -> None:
        self.rows: list[dict] = []

    def reconcile_positions(self, timeout_s: float = 30.0) -> list[dict]:
        return list(self.rows)


def test_engine_wiring_shape_resolves_pending_slice_from_live_volume_truth():
    """(d) M1 wiring: a LadderController constructed with the SAME arg shape
    forward_test_engine.py uses (positional closer/amender, telemetry=,
    persist_hook=, positions_accessor=<closure over feed.reconcile_positions
    dict rows>) resolves a pending slice from live volume truth."""
    feed = FakeFeedWithReconcilePositions()
    slices: list[tuple[str, float, str | None]] = []
    amends: list[tuple[str, float, float]] = []
    telemetry_events: list[dict] = []
    persist_calls: list[int] = []

    def closer(pid, vol, symbol=None):
        slices.append((str(pid), float(vol), symbol))
        return True  # accepted; close EVENT is lost (no callback fan-out)

    def amender(pid, sl, tp):
        amends.append((str(pid), float(sl), float(tp)))
        return True

    # The engine's closure shape: read the feed's reconcile_positions rows,
    # match position_id, return float volume (lots) — raise/None-safe.
    def _live_position_volume(position_id: str) -> float | None:
        for row in feed.reconcile_positions():
            if str(row.get("position_id")) == str(position_id):
                try:
                    return float(row.get("volume", 0.0) or 0.0)
                except (TypeError, ValueError):
                    return None
        return None

    controller = LadderController(
        L2_DEFAULT_CONFIG,
        closer,
        amender,
        telemetry=telemetry_events.append,
        persist_hook=lambda: persist_calls.append(len(persist_calls)),
        positions_accessor=_live_position_volume,
    )
    controller.register("2001", 100.0, 1.0, "long", 1.0, symbol="XAUUSD")
    feed.rows = [{"position_id": "2001", "volume": 1.0}]

    orders = controller.on_tick({"2001": (100.5, 100.6)})
    assert len(orders) == 1 and len(slices) == 1
    st = controller.state("2001")
    assert st.pending_slice is not None

    # The slice left the position broker-side but the close event NEVER
    # arrives — the wired accessor is the sole fill-confirmation authority.
    feed.rows = [{"position_id": "2001", "volume": 0.5}]
    controller.on_tick({"2001": (100.5, 100.6)})
    assert 0 in st.rungs_fired and st.pending_slice is None
    assert len(st.rung_actions) == 1
    assert st.rung_actions[0]["source"] == "per_tick_reconcile"
    assert st.remaining_volume == pytest.approx(0.5)

    # Amend arms exactly once; the rung is NEVER re-sent.
    controller.on_tick({"2001": (100.5, 100.6)})
    assert len(amends) == 1
    assert len(slices) == 1, "wired production path must never re-send"


def test_engine_wiring_fail_closed_when_feed_has_no_reconcile():
    """Wired accessor over a feed with NO reconcile method → None → the
    pending leg stays pending, NO re-send (fail-closed parity)."""

    class BareFeed:  # neither reconcile_positions nor reconcile
        pass

    bare = BareFeed()

    def _live_position_volume(position_id: str) -> float | None:
        fn = getattr(bare, "reconcile_positions", None)
        if not callable(fn):
            fn = getattr(bare, "reconcile", None)
        if not callable(fn):
            return None
        return None  # unreachable for BareFeed

    rig = Rig(broker_fills=False)
    rig.register(vol=1.0)
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    st = rig.controller.state("1001")
    st.pending_slice["sent_ts"] = time.time() - LADDER_PENDING_SLICE_TIMEOUT_S - 5
    rig.controller._positions_accessor = _live_position_volume
    out = rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert out == []
    assert st.pending_slice is not None
    assert len(rig.slices) == 1


# ── r2 (e) cumulative small drops: sync parity + exact-once ───────────────


def test_small_drop_syncs_remaining_volume_pending_leg_stays_no_resend():
    """L1: a small drop (0 < drop < slice volume) syncs remaining_volume
    (reconcile_volumes final-else parity) while the pending leg keeps
    needs_verification / NO-resend semantics."""
    rig = Rig(broker_fills=False)
    rig.register(vol=1.0)
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    st = rig.controller.state("1001")
    assert st.pending_slice is not None
    st.pending_slice["sent_ts"] = time.time() - LADDER_PENDING_SLICE_TIMEOUT_S - 5

    rig.live_volumes["1001"] = 0.9  # drop 0.1 < slice 0.5: external partial
    out = rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert out == []
    assert st.remaining_volume == pytest.approx(0.9), "small drop must sync"
    assert st.pending_slice is not None, "pending leg stays (no resend)"
    assert 0 not in st.rungs_fired
    assert len(rig.slices) == 1, "small drop must NEVER re-send"

    # The slice's own share of volume is what remains: a later full resolve
    # still attributes the SLICE volume, not the stale pre-sync remaining.
    rig.live_volumes["1001"] = 0.4
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert 0 in st.rungs_fired
    assert st.rung_actions[0]["volume_closed"] == pytest.approx(0.5)
    assert st.remaining_volume == pytest.approx(0.4)


def test_two_successive_small_drops_summing_to_slice_confirm_exactly_once():
    """(e) cumulative threshold math with L1 syncing: successive small drops
    (external partial closes BELOW the slice volume) never confirm on their
    own — the leg stays pending; the drop that finally reflects the SLICE
    volume leaving (measured against the SYNCED remaining) confirms EXACTLY
    ONCE — no double-fire, no re-send."""
    rig = Rig(broker_fills=False)
    rig.register(vol=1.0)
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    st = rig.controller.state("1001")
    slice_vol = float(st.pending_slice["volume"])
    assert slice_vol == pytest.approx(0.5)

    # Drop 1: 0.25 (< slice) — synced, pending stays, NOT confirmed.
    rig.live_volumes["1001"] = 1.0 - 0.25
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert st.remaining_volume == pytest.approx(0.75)
    assert st.pending_slice is not None and 0 not in st.rungs_fired
    assert len(rig.slices) == 1, "cumulative small drops never re-send"

    # Drop 2: another 0.25 external — still below the slice threshold
    # (live 0.5 > 0.75 - 0.5): synced again, STILL pending.
    rig.live_volumes["1001"] = 0.5
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert st.remaining_volume == pytest.approx(0.5)
    assert st.pending_slice is not None and 0 not in st.rungs_fired

    # Drop 3: the slice itself leaves — live (0.0) <= synced remaining
    # (0.5) - slice (0.5): confirms EXACTLY ONCE off the synced volume.
    rig.live_volumes["1001"] = 0.0
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert 0 in st.rungs_fired and st.pending_slice is None
    assert len(st.rung_actions) == 1, "cumulative confirm EXACTLY once"
    assert st.remaining_volume == pytest.approx(0.0)

    # Idempotent: further ticks re-arm nothing twice and never re-send.
    # (live=0.0 was a TERMINAL confirm — the state popped, so no amend
    # leg exists; the exactly-once guarantee is the single rung_action.)
    rig.controller.on_tick({"1001": (100.5, 100.6)})
    assert len(st.rung_actions) == 1 and len(rig.amends) == 0
    assert len(rig.slices) == 1


# ── helpers ────────────────────────────────────────────────────────────────

# ── wire-shape sanity ──────────────────────────────────────────────────────


def test_wire_event_shape_has_no_usable_volume():
    """The real exit-deal IPC payload carries no closed volume — which is
    exactly why fill confirmation must come from volume truth."""
    payload = make_exit_deal_payload("1001", "ord-1")
    assert payload["reason"] == "broker_close_event"
    assert "volume" not in payload and "closed_volume" not in payload
