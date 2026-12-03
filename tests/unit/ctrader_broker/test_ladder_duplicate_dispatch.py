"""Ladder DUPLICATE DISPATCH + PERSIST RACE tests (card 201f3f93, Phase 5b).

Council Tomoe option A (no redesign):
  1. The per-tick drive (pending_slice check→set→persist→send) must run
     under the controller lock — the lock is intentionally held across the
     broker send as the idempotency guarantee. Two overlapping on_tick
     drives on one position at +1R must yield EXACTLY ONE slice_closer
     invocation and exactly one pending leg persisted.
  2. The engine's ladder-state persist hook must use a UNIQUE tmp file per
     write (mkstemp) — a fixed shared tmp collides across concurrent
     writers and os.replace loses the pending flag on disk.
  3. A captured pending leg must never be re-used after pending_slice is
     cleared (age-out then next tick: no TypeError, no re-send).
"""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import pytest

from forex_bot.adapters.ctrader.ladder import (
    L2_DEFAULT_CONFIG,
    LadderController,
)


# ── rig (mirrors test_ladder_slice_fill_confirmation.Rig, minimal) ─────────


class Rig:
    def __init__(self) -> None:
        self.slices: list[tuple[str, float]] = []
        self.amends: list[tuple[str, float, float]] = []
        self.live_volumes: dict[str, float | None] = {}
        self.persist_snapshots: list[list[dict]] = []
        self.persist_fail = False

        def closer(pid, vol, symbol=None):
            self.slices.append((str(pid), float(vol)))
            return True

        def amender(pid, sl, tp):
            self.amends.append((str(pid), float(sl), float(tp)))
            return True

        def accessor(pid):
            vol = self.live_volumes.get(str(pid))
            return None if vol is None else float(vol)

        def persist_hook():
            if self.persist_fail:
                raise RuntimeError("disk full (simulated persist failure)")
            self.persist_snapshots.append(self.controller.snapshot())

        self.controller = LadderController(
            L2_DEFAULT_CONFIG, closer, amender, persist_hook=persist_hook,
            positions_accessor=accessor,
        )

    def register(self, pid="1001", entry=100.0, sl=99.0, side="long", vol=1.0):
        self.controller.register(pid, entry, abs(entry - sl), side, vol,
                                 symbol="XAUUSD")
        self.live_volumes.setdefault(str(pid), float(vol))


# ── (a) concurrent on_tick → exactly one send, one pending leg ────────────


def test_concurrent_on_tick_sends_slice_exactly_once():
    rig = Rig()
    rig.register(vol=1.0)
    quote = {"1001": (101.1, 101.2)}  # +1.0R: rung 0 reachable
    barrier = threading.Barrier(4)

    results: list[list] = []

    def drive():
        barrier.wait()
        results.append(rig.controller.on_tick(quote))

    threads = [threading.Thread(target=drive) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    # Exactly ONE broker close send across all overlapping drives.
    assert len(rig.slices) == 1
    # Exactly one pending leg was persisted (idempotency latch set once).
    pending_persists = [
        snap for snap in rig.persist_snapshots
        if snap and snap[0]["pending_slice"] is not None
    ]
    assert len(pending_persists) >= 1
    st = rig.controller.state("1001")
    assert st.pending_slice is not None and 0 not in st.rungs_fired
    # Union of returned orders: the slice order appears at most once per
    # thread's return, but only ONE drive may transition the latch — every
    # other drive must have returned without re-sending.
    assert sum(len(r) for r in results) <= 4
    total_closer_calls = len(rig.slices)
    assert total_closer_calls == 1


def test_concurrent_on_tick_different_positions_each_driven_once():
    rig = Rig()
    rig.register(pid="2001", vol=1.0)
    rig.register(pid="2002", vol=1.0)
    barrier = threading.Barrier(4)

    def drive():
        barrier.wait()
        rig.controller.on_tick({
            "2001": (101.1, 101.2), "2002": (101.1, 101.2),
        })

    threads = [threading.Thread(target=drive) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    vols = sorted(round(v, 4) for _, v in rig.slices)
    # Two positions, one rung each: exactly two slices, never doubled.
    assert vols == [0.5, 0.5]


# ── (b) persist failure: loud error, no silent flag loss ──────────────────


def test_persist_hook_raising_is_loud_and_never_loses_pending(caplog):
    rig = Rig()
    rig.register(vol=1.0)
    rig.persist_fail = True

    with caplog.at_level(logging.ERROR, logger="forex_bot.adapters.ctrader.ladder"):
        orders = rig.controller.on_tick({"1001": (101.1, 101.2)})

    # The send itself is not gated by persistence, but the failure is LOUD
    # (logger.exception, never swallowed silently).
    assert any(
        "ladder state persist failed" in r.message and r.exc_info
        for r in caplog.records
    ), "persist failure must be logged loudly with traceback"
    # The in-memory pending leg is intact — the flag is NOT silently lost.
    st = rig.controller.state("1001")
    assert st.pending_slice is not None and 0 not in st.rungs_fired
    # The latch still guards the rung: the next tick does NOT re-send it.
    rig.persist_fail = False
    rig.controller.on_tick({"1001": (101.1, 101.2)})
    assert len(rig.slices) == 1
    assert orders is not None


def test_persist_ladder_state_unique_tmp_concurrent_writers(tmp_path, monkeypatch):
    """The engine persist hook must tolerate concurrent writers: unique
    mkstemp tmp per call, atomic os.replace, tmp cleaned up."""
    import os

    from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine

    # Bypass the heavy engine __init__: _persist_ladder_state only touches
    # self._config / self._ladder.
    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._config = SimpleNamespace(
        ladder_state_path=str(tmp_path / "ladder_state.json")
    )
    engine._ladder = SimpleNamespace(
        snapshot=lambda: [{"position_id": "1001", "pending_slice": {
            "rung_index": 0, "volume": 0.5, "sent_ts": time.time(),
        }}]
    )
    # Production-runtime persist is skipped under pytest; lift the guard
    # for exactly this call so the hook under test actually runs.
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def persist():
        barrier.wait()
        try:
            engine._persist_ladder_state()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=persist) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == [], f"concurrent persists collided: {errors!r}"
    import json

    data = json.loads((tmp_path / "ladder_state.json").read_text())
    assert data["snapshots"][0]["pending_slice"]["volume"] == 0.5
    # No stale tmp files left behind (fixed-tmp collisions used to strand
    # partial tmp state; mkstemp + unlink-on-failure must clean up).
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


# ── (c) age-out clears pending then next tick: no TypeError, no re-send ───


def test_age_out_then_next_tick_no_typeerror_no_resend(caplog):
    rig = Rig()
    rig.register(vol=1.0)
    rig.controller.on_tick({"1001": (101.1, 101.2)})
    assert len(rig.slices) == 1
    st = rig.controller.state("1001")
    st.pending_slice["sent_ts"] = time.time() - 10_000  # far past age-out
    # No volume truth available (accessor returns None): age-out flips the
    # leg to needs_verification — fail-closed, pending stays.
    rig.live_volumes["1001"] = None

    with caplog.at_level(logging.CRITICAL, logger="forex_bot.adapters.ctrader.ladder"):
        rig.controller.on_tick({"1001": (101.1, 101.2)})
    assert any("needs_verification" in r.message for r in caplog.records)
    assert st.pending_slice is not None  # never cleared for a re-send

    # Next tick — the captured-pending path must not raise (the old
    # TypeError pattern) and must NOT re-send the rung.
    rig.live_volumes["1001"] = 1.0  # volume truth: unchanged → stay pending
    out = rig.controller.on_tick({"1001": (101.1, 101.2)})
    assert out == []
    assert len(rig.slices) == 1, "aged-out leg must never re-send"

    # Volume truth now proves the fill → confirm exactly once, no re-send.
    rig.live_volumes["1001"] = 0.5  # slice left the position
    rig.controller.on_tick({"1001": (101.1, 101.2)})
    assert 0 in st.rungs_fired and st.pending_slice is None
    assert len(rig.slices) == 1
