"""Card 051109bb — rehydrate-on-live reachability with a BrokerSpotFeed-shaped
feed (NOT OpenApiSpotFeed), post-bd99ac11 capability gate.

Proves, end to end through engine.start():
(a) the preflight block is ENTERED for a broker-shaped feed;
(b) _rehydrate_startup_positions is CALLED with the fetched positions and
    the call site logs "preflight rehydrate: N considered, M registered";
(c) idempotency — a double rehydrate pass never double-registers
    (ladder is_managed guard); registered count reflects it;
(d) the IPC-unanswered path logs the named loud WARNING and startup
    continues (no crash, no silent empty book);
(e) broker-mode balance sync: the sanctioned read-only `account` IPC
    accessor is applied to the two-balance model (current_balance ← live,
    starting_balance untouched).
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT / "src" / "forex_bot"))
sys.path.insert(0, str(_PROJECT_ROOT / "scripts"))

import launch_blend_forward_test as _launcher  # noqa: E402


_ROWS = [
    {
        "position_id": 12345,
        "symbol": "EURUSD",
        "direction": "LONG",
        "volume": 0.5,
        "entry_price": 1.0842,
        "stop_loss": 1.08,
        "take_profit": 1.095,
    }
]


class _FakeLadder:
    """Minimal ladder controller standing in for the real seam consumer."""

    def __init__(self):
        self._managed: set[str] = set()
        self.registrations: list[str] = []

    def is_managed(self, pid: str) -> bool:
        return pid in self._managed

    def register(self, pid, entry, risk_dist, side, volume) -> None:
        self._managed.add(str(pid))
        self.registrations.append(str(pid))

    def reconcile_volumes(self, live_vols, *, full_coverage: bool = False) -> None:
        pass


class _BrokerFeedStub:
    """Duck-typed BrokerSpotFeed shape — reconcile_positions + sanctioned
    read-only `account` balance IPC; deliberately NOT OpenApiSpotFeed."""

    broker_routed = True

    def __init__(self, rows=None, exc=None, balance=None):
        self.rows = rows if rows is not None else []
        self.exc = exc
        self.balance = balance
        self.reconcile_calls = 0
        self.account_calls = 0

    def reconcile_positions(self, timeout_s: float = 30.0):
        self.reconcile_calls += 1
        if self.exc is not None:
            raise self.exc
        return self.rows

    def account_balance(self, timeout_s: float = 15.0):
        self.account_calls += 1
        return self.balance

    def stop(self):
        pass

    def on_tick(self, cb):
        pass


def _build_engine(monkeypatch, feed, real_rehydrate: bool = False):
    cfg = _launcher.ForwardTestConfig(live_mode=False, broker_feed=True)
    engine = _launcher.BlendForwardTestEngine(config=cfg, strategies=[])
    monkeypatch.setattr(
        engine, "_start_market_feed", lambda auto_subscribe=None: True
    )
    engine._market_feed = feed
    engine._blend_runner = MagicMock()
    engine._ladder = _FakeLadder()
    engine._seed_existing_positions = MagicMock()
    if not real_rehydrate:
        engine._rehydrate_startup_positions = MagicMock()
    return engine


def _positions(rows):
    return [SimpleNamespace(**r) for r in rows]


_LIVE_SHAPED_ROWS = [
    {  # exactly what the r3 coercing reconciler emits for the live payload
        "position_id": 308260372,
        "symbol": "SYMBOL_4",
        "direction": "long",
        "side": "BUY",
        "volume": 0.71,
        "entry_price": 160.791,
        "stop_loss": 160.682,
        "take_profit": 160.899,
        "open_time": "2026-12-03T09:12:44+00:00",
    },
    {
        "position_id": 308260373,
        "symbol": "SYMBOL_4",
        "direction": "short",
        "side": "SELL",
        "volume": 0.20,
        "entry_price": 160.804,
        "stop_loss": None,
        "take_profit": 160.901,
        "open_time": None,
    },
]


def test_f_rehydrate_consumes_float_rows_live_shaped(monkeypatch, caplog) -> None:
    """Live restart 17:37:23Z regression (bd99ac11 r3): the full preflight
    path (seed + real rehydrate + ladder) consumes reconciler rows whose
    entry/sl/volume are FLOATS — no TypeError, both positions register."""
    feed = _BrokerFeedStub(rows=_LIVE_SHAPED_ROWS)
    engine = _build_engine(monkeypatch, feed, real_rehydrate=True)
    with caplog.at_level(logging.INFO):
        assert engine.start() is True
    try:
        messages = [r.getMessage() for r in caplog.records]
        assert "preflight: 2 open position(s) considered" in messages
        assert "preflight rehydrate: 2 considered" in messages
        # Position 2 has sl=None → incomplete geometry → F1 fallback skip;
        # only the fully-typed row registers. No TypeError anywhere.
        assert "preflight rehydrate: 1 registered" in messages
        assert engine._ladder.registrations == ["308260372"]
    finally:
        engine.stop()


def test_a_b_preflight_entered_and_rehydrate_called_with_registration_log(
    monkeypatch, caplog
) -> None:
    """(a)+(b): broker-shaped feed enters preflight; real rehydrate pass
    registers via the is_managed-guarded seam; the call site logs the
    considered/registered outcome."""
    feed = _BrokerFeedStub(rows=_ROWS)
    engine = _build_engine(monkeypatch, feed, real_rehydrate=True)
    with caplog.at_level(logging.INFO):
        assert engine.start() is True
    try:
        assert feed.reconcile_calls == 1
        messages = [r.getMessage() for r in caplog.records]
        assert "preflight: 1 open position(s) considered" in messages
        assert "preflight rehydrate: 1 considered" in messages
        assert "preflight rehydrate: 1 registered" in messages
        assert engine._ladder.registrations == ["12345"]
    finally:
        engine.stop()


def test_c_double_rehydrate_is_idempotent(monkeypatch) -> None:
    """(c): a second rehydrate pass must not double-register — the ladder
    is_managed guard skips already-managed ids and the registered count
    drops to 0."""
    feed = _BrokerFeedStub(rows=_ROWS)
    engine = _build_engine(monkeypatch, feed, real_rehydrate=True)
    monkeypatch.setattr(
        engine, "_start_market_feed", lambda auto_subscribe=None: True
    )
    positions = _positions(_ROWS)
    first = engine._rehydrate_startup_positions(positions)
    second = engine._rehydrate_startup_positions(positions)
    assert first == 1
    assert second == 0
    assert engine._ladder.registrations == ["12345"]  # exactly once


def test_d_ipc_unanswered_is_loud_and_startup_continues(
    monkeypatch, caplog
) -> None:
    """(d): positions IPC raising through the retry ladder → the named
    WARNING naming sizer seed / ladder reconcile / rehydrate SKIPPED;
    startup continues; no registration happened."""
    feed = _BrokerFeedStub(exc=RuntimeError("ipc timeout"))
    engine = _build_engine(monkeypatch, feed, real_rehydrate=True)
    with caplog.at_level(logging.WARNING):
        assert engine.start() is True
    try:
        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "preflight positions read failed after retries" in m
            and "SKIPPED" in m
            for m in messages
        )
        assert engine._ladder.registrations == []
    finally:
        engine.stop()


def test_e_broker_mode_balance_sync_applied(monkeypatch, caplog) -> None:
    """(e): broker-mode balance sync fetches via the sanctioned read-only
    `account` IPC accessor and applies the two-balance model: risk-guard
    current_balance ← live; starting_balance untouched. Driven directly
    (the launcher wrapper constructs its own PaperTrader inside start())."""
    feed = _BrokerFeedStub(rows=_ROWS, balance=4321.5)
    engine = _build_engine(monkeypatch, feed)
    rg = MagicMock()
    rg._starting_balance = 10000.0
    rg._current_day = None
    pt = MagicMock()
    pt._risk_guard = rg
    engine._paper_trader = pt
    with caplog.at_level(logging.INFO):
        engine._sync_broker_balance()
    assert feed.account_calls == 1
    rg.update_balance.assert_called_once_with(4321.5)
    assert pt._current_balance == 4321.5
    assert rg._starting_balance == 10000.0  # starting balance untouched
    assert engine._live_balance == 4321.5
    messages = [r.getMessage() for r in caplog.records]
    assert any("[Balance Sync] RiskGuard synced" in m for m in messages)


def test_e2_broker_balance_unanswered_is_named_warning(
    monkeypatch, caplog
) -> None:
    """Broker `account` IPC answering None → named WARNING, startup keeps
    the starting balance (fail-soft, never a crash)."""
    feed = _BrokerFeedStub(rows=_ROWS, balance=None)
    engine = _build_engine(monkeypatch, feed)
    rg = MagicMock()
    pt = MagicMock()
    pt._risk_guard = rg
    engine._paper_trader = pt
    with caplog.at_level(logging.WARNING):
        engine._sync_broker_balance()
    assert feed.account_calls == 1
    rg.update_balance.assert_not_called()
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "broker `account` IPC returned no balance" in m for m in messages
    )
