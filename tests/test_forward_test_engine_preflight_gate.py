"""Card bd99ac11 — forward_test_engine start() preflight uses a capability
gate (callable reconcile_positions OR reconcile), not
isinstance(OpenApiSpotFeed).
A duck-typed BrokerSpotFeed-shaped feed must ENTER the preflight block;
an OpenApiSpotFeed-shaped feed (reconcile, NOT reconcile_positions) must
ALSO enter it (r2 regression test for Rin's HIGH); retry/backoff failures
are LOUD and skip seed/ladder/rehydrate; a feed with neither accessor
logs a loud UNTRACKED warning and sets the health flag.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT / "src" / "forex_bot"))
sys.path.insert(0, str(_PROJECT_ROOT / "scripts"))

import launch_blend_forward_test as _launcher  # noqa: E402


class _BrokerFeedStub:
    """Duck-typed BrokerSpotFeed shape — deliberately NOT OpenApiSpotFeed."""

    broker_routed = True

    def __init__(self, rows=None, exc=None):
        self.rows = rows if rows is not None else []
        self.exc = exc
        self.reconcile_calls = 0
        self.stop_calls = 0

    def reconcile_positions(self, timeout_s: float = 30.0):
        self.reconcile_calls += 1
        if self.exc is not None:
            raise self.exc
        return self.rows

    def stop(self):
        self.stop_calls += 0  # engine.stop calls feed.stop if wired

    def on_tick(self, cb):
        pass


class _OpenApiFeedStub:
    """Duck-typed OpenApiSpotFeed shape — reconcile() only, no
    reconcile_positions (card bd99ac11 r2 regression surface)."""

    def __init__(self, rows=None, exc=None):
        self.rows = rows if rows is not None else []
        self.exc = exc
        self.reconcile_calls = 0

    def reconcile(self, timeout: float = 30.0):
        self.reconcile_calls += 1
        if self.exc is not None:
            raise self.exc
        return self.rows

    def stop(self):
        pass

    def on_tick(self, cb):
        pass


def _build_engine(monkeypatch, feed):
    cfg = _launcher.ForwardTestConfig(live_mode=False, broker_feed=True)
    engine = _launcher.BlendForwardTestEngine(config=cfg, strategies=[])
    monkeypatch.setattr(
        engine, "_start_market_feed", lambda auto_subscribe=None: True
    )
    engine._market_feed = feed
    engine._blend_runner = MagicMock()
    engine._ladder = MagicMock()
    engine._seed_existing_positions = MagicMock()
    engine._rehydrate_startup_positions = MagicMock()
    return engine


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


def test_preflight_enters_for_broker_feed_capability(
    monkeypatch, caplog
) -> None:
    """BrokerSpotFeed-shaped (non-OpenApiSpotFeed) feed enters preflight."""
    feed = _BrokerFeedStub(rows=_ROWS)
    engine = _build_engine(monkeypatch, feed)
    with caplog.at_level(logging.INFO):
        assert engine.start() is True
    try:
        assert feed.reconcile_calls == 1
        messages = [r.getMessage() for r in caplog.records]
        assert "preflight: 1 open position(s) considered" in messages
        engine._seed_existing_positions.assert_called_once()
        seeded = engine._seed_existing_positions.call_args[0][0]
        assert len(seeded) == 1
        assert getattr(seeded[0], "position_id") == 12345  # dict→namespace
        engine._rehydrate_startup_positions.assert_called_once()
        assert "preflight rehydrate: 1 considered" in messages
    finally:
        engine.stop()


def test_preflight_enters_for_openapi_reconcile_capability(
    monkeypatch, caplog
) -> None:
    """OpenApiSpotFeed-shaped feed (reconcile, NO reconcile_positions) also
    enters preflight and its rows reach seed/rehydrate (r2 regression for
    Rin's HIGH: the r1 gate silently excluded OpenApiSpotFeed)."""
    feed = _OpenApiFeedStub(rows=_ROWS)
    engine = _build_engine(monkeypatch, feed)
    with caplog.at_level(logging.INFO):
        assert engine.start() is True
    try:
        assert feed.reconcile_calls == 1
        messages = [r.getMessage() for r in caplog.records]
        assert "preflight: 1 open position(s) considered" in messages
        engine._seed_existing_positions.assert_called_once()
        seeded = engine._seed_existing_positions.call_args[0][0]
        assert len(seeded) == 1
        assert getattr(seeded[0], "position_id") == 12345
        engine._rehydrate_startup_positions.assert_called_once()
        assert "preflight rehydrate: 1 considered" in messages
    finally:
        engine.stop()


def test_preflight_seed_consumes_float_rows_live_shaped(monkeypatch, caplog) -> None:
    """Live restart 17:37:23Z regression (bd99ac11 r3): the seed path must
    consume rows whose entry/sl/volume are FLOATS (as the reconciler now
    emits) without a TypeError — the live failure was float - str."""
    import types

    feed = _BrokerFeedStub(
        rows=[
            {
                "position_id": 308260372,
                "symbol": "SYMBOL_4",
                "direction": "long",
                "side": "BUY",
                "volume": 0.71,
                "entry_price": 160.791,
                "stop_loss": 160.682,
                "take_profit": 160.899,
                "open_time": "2026-12-03T09:12:44+00:00",
            }
        ]
    )
    engine = _build_engine(monkeypatch, feed)
    positions = [
        types.SimpleNamespace(**r) for r in feed.reconcile_positions()
    ]
    sizer = MagicMock()
    sym_info = MagicMock(pip_size=0.1, pip_value_per_lot=1.0)
    import adapters.ctrader.forward_test_engine as _fte

    monkeypatch.setattr(_fte, "get_symbol_info", lambda _s: sym_info)
    # Must not raise TypeError (was: float - str on raw IPC strings).
    _launcher.BlendForwardTestEngine._seed_existing_positions(
        engine, positions, sizer
    )
    sizer.register.assert_called_once()
    args = sizer.register.call_args[0]
    assert args[0] == "seeded_308260372"
    assert isinstance(args[1], float) and args[1] > 0.0


def test_preflight_failure_is_loud_and_skips(monkeypatch, caplog) -> None:
    """Reconcile raising always → 3 attempts, WARNING, seed/rehydrate skipped,
    startup continues."""
    feed = _BrokerFeedStub(rows=_ROWS, exc=RuntimeError("ipc down"))
    engine = _build_engine(monkeypatch, feed)
    with caplog.at_level(logging.INFO):
        assert engine.start() is True  # startup continues
    try:
        assert feed.reconcile_calls == 3  # 0s + 2s + 4s backoff attempts
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any(
            "preflight positions read failed after retries" in m
            and "live positions UNTRACKED" in m
            for m in warnings
        )
        engine._seed_existing_positions.assert_not_called()
        engine._rehydrate_startup_positions.assert_not_called()
        assert engine._health.preflight_skipped is not None
        assert "RuntimeError" in engine._health.preflight_skipped
    finally:
        engine.stop()


def test_preflight_skipped_for_feed_without_capability(
    monkeypatch, caplog
) -> None:
    """Feed with neither accessor → loud WARNING + health flag, no seed."""
    feed = MagicMock(spec=["stop", "is_running", "symbols", "on_tick"])
    engine = _build_engine(monkeypatch, feed)
    with caplog.at_level(logging.WARNING):
        assert engine.start() is True
    try:
        engine._seed_existing_positions.assert_not_called()
        engine._rehydrate_startup_positions.assert_not_called()
        warnings = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]
        assert any(
            "no positions accessor" in m and "live positions UNTRACKED" in m
            for m in warnings
        )
        assert engine._health.preflight_skipped is not None
        assert "MagicMock" in engine._health.preflight_skipped
    finally:
        engine.stop()
