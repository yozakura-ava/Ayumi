"""Card bdc30c8f — startup far-TP normalization for ladder-tracked positions.

After the rehydrate pass, every ladder-tracked position must carry the
ladder's far_tp as its broker TP. Proves, against the engine's real
normalization pass and a BrokerSpotFeed-shaped feed:

(a) a rehydrated tracked position whose broker TP sits at +1R → exactly ONE
    TP-only amend issued, with the captured IPC params carrying the ladder's
    own far-tp target and the UNCHANGED current SL;
(b) a broker TP already at far_tp → no amend call (tolerance skip);
(c) an amend executor rejection → LOUD retry log, startup path continues
    (no raise, summary still emitted);
(d) a position with a pending slice close → deferred INFO, never an amend;
(e) a second run after a successful amend is an idempotent no-op.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT / "src" / "forex_bot"))
sys.path.insert(0, str(_PROJECT_ROOT / "scripts"))

import launch_blend_forward_test as _launcher  # noqa: E402

from forex_bot.adapters.ctrader.ladder import (  # noqa: E402
    L2_DEFAULT_CONFIG,
    LadderController,
    price_at_r,
)

FAR_TP_R = L2_DEFAULT_CONFIG.far_tp_r  # 3.0
ENTRY = 1.0842
RISK = 0.0042
SL = 1.08
VOL = 0.5
PID = "12345"
FAR_TP = price_at_r(ENTRY, RISK, "long", FAR_TP_R)  # the ladder's own target


class _BrokerFeedStub:
    """Duck-typed BrokerSpotFeed shape (reconcile_positions present so the
    preflight capability gate would admit it); amend_sl_tp records IPC."""

    broker_routed = True

    def __init__(self):
        self.amend_calls: list[tuple[str, float, float]] = []
        self.amend_ok = True

    def amend_sl_tp(self, position_id, sl, tp):
        self.amend_calls.append((str(position_id), float(sl), float(tp)))
        return self.amend_ok

    def stop(self):
        pass

    def on_tick(self, cb):
        pass


def _row(tp):
    """BrokerSpotFeed reconciler row shape (typed floats)."""
    return {
        "position_id": int(PID),
        "symbol": "EURUSD",
        "direction": "long",
        "side": "BUY",
        "volume": VOL,
        "entry_price": ENTRY,
        "stop_loss": SL,
        "take_profit": tp,
    }


def _engine_with_tracked_position(monkeypatch, row):
    feed = _BrokerFeedStub()
    cfg = _launcher.ForwardTestConfig(live_mode=False, broker_feed=True)
    engine = _launcher.BlendForwardTestEngine(config=cfg, strategies=[])
    engine._market_feed = feed
    engine._blend_runner = None
    # Real ladder controller with the real L2 config — the far-tp target is
    # derived from ITS OWN computation, never re-derived by the engine.
    engine._ladder = LadderController(
        L2_DEFAULT_CONFIG, None, feed.amend_sl_tp
    )
    engine._ladder_amend_executor = feed.amend_sl_tp  # production wiring
    engine._ladder.register(PID, ENTRY, RISK, "long", VOL, symbol="EURUSD")
    positions = [SimpleNamespace(**row)]
    return engine, feed, positions


def test_a_off_target_tp_issues_one_amend_with_far_tp_and_unchanged_sl(
    monkeypatch, caplog
) -> None:
    """Broker TP at +1R (pre-restart entry geometry) → ONE TP-only amend;
    captured IPC params carry the ladder far_tp and the UNCHANGED SL."""
    entry_tp = price_at_r(ENTRY, RISK, "long", 1.0)
    engine, feed, positions = _engine_with_tracked_position(
        monkeypatch, _row(entry_tp)
    )
    with caplog.at_level(logging.INFO):
        engine._normalize_tracked_far_tp(positions)
    assert feed.amend_calls == [(PID, SL, FAR_TP)]  # TP-only: SL unchanged
    messages = [r.getMessage() for r in caplog.records]
    assert any(f"{PID} amended" in m for m in messages)
    assert any(
        "far-tp normalization: 1 amended, 0 already-at-target, 0 deferred" in m
        for m in messages
    )


def test_b_already_at_far_tp_is_a_no_op(monkeypatch, caplog) -> None:
    """Broker TP already at far_tp → tolerance skip, zero amend calls."""
    engine, feed, positions = _engine_with_tracked_position(
        monkeypatch, _row(FAR_TP)
    )
    with caplog.at_level(logging.INFO):
        engine._normalize_tracked_far_tp(positions)
    assert feed.amend_calls == []
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "far-tp normalization: 0 amended, 1 already-at-target, 0 deferred" in m
        for m in messages
    )


def test_c_amend_rejection_is_loud_and_startup_continues(
    monkeypatch, caplog
) -> None:
    """Executor returns False (broker rejection) → LOUD retry warning naming
    the pid, no raise, the pass finishes and still emits its summary."""
    entry_tp = price_at_r(ENTRY, RISK, "long", 1.0)
    engine, feed, positions = _engine_with_tracked_position(
        monkeypatch, _row(entry_tp)
    )
    feed.amend_ok = False
    with caplog.at_level(logging.INFO):
        engine._normalize_tracked_far_tp(positions)  # must not raise
    assert len(feed.amend_calls) == 1  # the attempt happened, exactly once
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        f"{PID} amend REJECTED" in m and "retry at next startup" in m
        for m in messages
    )
    assert any(
        "far-tp normalization: 0 amended, 0 already-at-target, 1 deferred" in m
        for m in messages
    )


def test_d_pending_slice_position_is_deferred_not_amended(
    monkeypatch, caplog
) -> None:
    """Pending slice close for the pid → deferred INFO naming the pid; no
    amend is issued (the rung machinery owns the position right now)."""
    entry_tp = price_at_r(ENTRY, RISK, "long", 1.0)
    engine, feed, positions = _engine_with_tracked_position(
        monkeypatch, _row(entry_tp)
    )
    state = engine._ladder.state(PID)
    state.pending_slice = {
        "rung_index": 0,
        "volume": 0.25,
        "symbol": "EURUSD",
    }
    with caplog.at_level(logging.INFO):
        engine._normalize_tracked_far_tp(positions)
    assert feed.amend_calls == []
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        f"far-tp normalization: {PID} deferred" in m and "pending" in m
        for m in messages
    )
    assert any(
        "far-tp normalization: 0 amended, 0 already-at-target, 1 deferred" in m
        for m in messages
    )


def test_e_second_run_is_idempotent(monkeypatch) -> None:
    """After the first pass amends TP→far_tp (stub reflects the new broker
    TP), a second pass issues zero amends — restart-idempotent."""
    entry_tp = price_at_r(ENTRY, RISK, "long", 1.0)
    row = _row(entry_tp)
    engine, feed, _ = _engine_with_tracked_position(monkeypatch, row)
    engine._normalize_tracked_far_tp([SimpleNamespace(**row)])
    assert feed.amend_calls == [(PID, SL, FAR_TP)]
    # Broker accepted: row now carries the far TP (what the reconciler
    # returns on the next startup).
    updated = [SimpleNamespace(**_row(FAR_TP))]
    engine._normalize_tracked_far_tp(updated)
    assert feed.amend_calls == [(PID, SL, FAR_TP)]  # no second amend


def test_f_broker_sl_missing_defers_fail_closed(monkeypatch, caplog) -> None:
    """Broker SL unknown (stop_loss None) → fail-closed DEFER, never an
    amend: a TP-only amend still round-trips the current SL, so amending
    without knowing it could clobber the stop."""
    entry_tp = price_at_r(ENTRY, RISK, "long", 1.0)
    row = _row(entry_tp)
    row["stop_loss"] = None
    engine, feed, positions = _engine_with_tracked_position(
        monkeypatch, row
    )
    with caplog.at_level(logging.INFO):
        engine._normalize_tracked_far_tp(positions)
    assert feed.amend_calls == []
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        f"far-tp normalization: {PID} deferred" in m and "SL" in m
        for m in messages
    )
    assert any(
        "far-tp normalization: 0 amended, 0 already-at-target, 1 deferred" in m
        for m in messages
    )


def test_g_tiering_off_pass_never_runs(monkeypatch, caplog) -> None:
    """Tiering OFF — ladder controller not registered (variant None) or the
    amend executor not wired — the normalization pass never runs and no
    amend is issued."""
    entry_tp = price_at_r(ENTRY, RISK, "long", 1.0)
    row = _row(entry_tp)

    # (1) no ladder controller at all (pass not registered)
    feed = _BrokerFeedStub()
    cfg = _launcher.ForwardTestConfig(live_mode=False, broker_feed=True)
    engine = _launcher.BlendForwardTestEngine(config=cfg, strategies=[])
    engine._market_feed = feed
    engine._blend_runner = None
    engine._ladder = None
    engine._ladder_amend_executor = feed.amend_sl_tp
    with caplog.at_level(logging.INFO):
        engine._normalize_tracked_far_tp([SimpleNamespace(**row)])
    assert feed.amend_calls == []
    assert not any(
        "far-tp normalization" in r.getMessage() for r in caplog.records
    )

    # (2) ladder registered but amend executor None (executors disabled)
    engine2, feed2, positions2 = _engine_with_tracked_position(
        monkeypatch, row
    )
    engine2._ladder_amend_executor = None
    with caplog.at_level(logging.INFO):
        engine2._normalize_tracked_far_tp(positions2)
    assert feed2.amend_calls == []
    assert not any(
        "far-tp normalization" in r.getMessage() for r in caplog.records
    )


# ── card c25adf0c: rehydrated far-TP amend through the REAL adapter ───────


def test_rehydrated_row_far_tp_amend_reaches_ipc_with_resolved_symbol(
    monkeypatch, tmp_path
) -> None:
    """Rehydrated ladder-tracked pid (no order event this process run →
    empty _tracked_positions): the far-TP amend must still reach broker IPC
    with the symbol resolved via ONE reconcile lookup and ref_price from
    the real tick (c25adf0c _sl_amender + amend seeding)."""
    from unittest.mock import MagicMock

    from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed

    feed = BrokerSpotFeed(
        symbols=["EURUSD"],
        account_id=42,
        client_factory=lambda **_kw: MagicMock(),
    )
    feed._client = MagicMock()
    feed._client.request.return_value = {"status": "submitted", "error_code": None}
    feed.get_tick = lambda name: SimpleNamespace(bid=ENTRY, ask=ENTRY + 0.0003)
    reconcile_calls = []
    _row_dict = _row(price_at_r(ENTRY, RISK, "long", 1.0))  # broker TP at +1R

    def _reconcile():
        reconcile_calls.append(1)
        return [_row_dict]

    feed.reconcile_positions = _reconcile

    cfg = _launcher.ForwardTestConfig(
        live_mode=False,
        broker_feed=True,
        ladder_variant="L2",
        ladder_executors_enabled=True,
        ladder_state_path=str(tmp_path / "ladder_state.json"),
    )
    engine = _launcher.BlendForwardTestEngine(config=cfg, strategies=[])
    engine._market_feed = feed
    engine._blend_runner = None
    engine._setup_ladder()  # production wiring: _ladder_amend_executor = _sl_amender
    # Rehydrated registration: NO symbol kwarg (old-schema restore shape).
    engine._ladder.register(PID, ENTRY, RISK, "long", VOL)
    assert not feed._tracked_positions, "rehydrated pid has no tracked entry"

    engine._normalize_tracked_far_tp([SimpleNamespace(**_row_dict)])

    assert len(reconcile_calls) == 1  # exactly ONE lookup for this pid
    args, kwargs = feed._client.request.call_args
    assert args[0] == "amend-position"
    params = args[1]
    assert params["position_id"] == int(PID)
    assert params["tp"] == pytest.approx(FAR_TP)
    assert params["sl"] == pytest.approx(SL)          # SL unchanged
    assert params["ref_price"] == pytest.approx(ENTRY)  # bid — long
    assert kwargs.get("timeout_s") == 25.0
    # the amend seeded the tracked entry for subsequent amends/slices
    seeded = feed._tracked_positions[int(PID)]
    assert seeded["symbol"] == "EURUSD"
    assert seeded["direction"] == "long"
    assert seeded["order_id"] == "amend-seed-12345"
