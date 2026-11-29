"""Card 0b27abc1 — eval-warmup visibility tests (incident 2026-11-20).

Broker-mode cold-start warmup was INVISIBLE at INFO: ``_on_tick``
early-returned below ``min_bars_for_evaluation`` with no log line, which
produced a false HIGH this morning (evals had actually begun 08:05Z).
Covers: once-per-completed-bar [S1 Warmup] INFO + flag consumption,
at-threshold behavior unchanged (eval fires, no warmup line), the [S1
Health] ``warmup=`` suffix, and the heartbeat snapshot's
``strategy_evals_total`` / ``strategies_in_warmup`` fields.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from adapters.ctrader.forward_test_engine import ForwardTestConfig, ForwardTestEngine
from backtest.engine import Bar


def _make_bar(time, open_=1800.0, high=1801.0, low=1799.0, close=1800.5, volume=10.0):
    return Bar(time=time, open=open_, high=high, low=low, close=close, volume=volume)


def _make_bars(n, period_minutes=15, start=None):
    if start is None:
        start = datetime(2026, 11, 20, 7, 0, tzinfo=timezone.utc)
    return [
        _make_bar(start + timedelta(minutes=period_minutes * i))
        for i in range(n)
    ]


def _make_forming_bar(ts):
    return Bar(time=ts, open=2633.0, high=2633.4, low=2632.9,
               close=2633.2, volume=5.0)


def _make_tick(ts=None):
    if ts is None:
        ts = datetime(2026, 11, 20, 7, 45, 30, tzinfo=timezone.utc)
    from adapters.ctrader.protocols import Tick as EngineTick

    return EngineTick(symbol="XAUUSD", bid=2633.10, ask=2633.30, timestamp=ts)


@pytest.fixture
def engine_small_threshold(tmp_path):
    """Engine mirroring the production M15-strategy shape with a small
    eval threshold so bar seeding stays light (threshold=5)."""
    with (
        patch.object(ForwardTestEngine, "_build_live_credentials", return_value=None),
        patch.object(ForwardTestEngine, "_enforce_remediation_gate", return_value=None),
    ):
        cfg = ForwardTestConfig(
            symbol="XAUUSD",
            bar_period_minutes=60,
            min_bars_for_evaluation=5,
            starting_balance=10000.0,
            strategy_timeframes={"Killzone Momentum": 15},
        )
        strategy = MagicMock()
        strategy.name = "Killzone Momentum"
        strategy.timeframe_minutes = 15
        engine = ForwardTestEngine(config=cfg, strategies=[strategy])
    # _on_tick's feed lookup is irrelevant here — pin the resolved symbol.
    engine._resolve_symbol_name = lambda tick: "XAUUSD"
    return engine


class TestWarmupVisibility:
    """Card 0b27abc1: broker-mode cold-start warmup must be visible."""

    def test_below_threshold_completed_bar_logs_once_and_consumes_flag(
        self, engine_small_threshold, caplog
    ):
        engine = engine_small_threshold
        key = engine._bar_key("XAUUSD", 15)
        engine._bars[key] = _make_bars(3)
        engine._current_bar[key] = _make_forming_bar(
            datetime(2026, 11, 20, 7, 45, tzinfo=timezone.utc)
        )
        engine._bar_completed[key] = True  # a bar JUST completed

        spy = MagicMock()
        engine._evaluate_strategies = spy

        tick = _make_tick()
        with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
            engine._on_tick(tick)  # 1st tick below threshold: logs ONCE
            engine._on_tick(tick)  # 2nd tick, same bar: NO second line

        warmups = [r for r in caplog.records if "[S1 Warmup]" in r.message]
        assert len(warmups) == 1, f"expected exactly one warmup line, got {len(warmups)}"
        assert warmups[0].levelno == logging.INFO
        assert (
            "[S1 Warmup] symbol=XAUUSD bars=4/5 (tf=M15) — evaluation deferred"
            == warmups[0].message
        )
        # Flag consumed: subsequent completed-bar detection is fresh.
        assert engine._bar_completed[key] is False
        # Warmup NEVER evaluates.
        spy.assert_not_called()

    def test_second_completed_bar_logs_again(self, engine_small_threshold, caplog):
        """Once-per-completed-bar, not once-per-lifetime: the next
        completed bar logs one more warmup line."""
        engine = engine_small_threshold
        key = engine._bar_key("XAUUSD", 15)
        engine._bars[key] = _make_bars(3)
        engine._current_bar[key] = _make_forming_bar(
            datetime(2026, 11, 20, 7, 45, tzinfo=timezone.utc)
        )
        tick = _make_tick()
        with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
            engine._bar_completed[key] = True
            engine._on_tick(tick)
            engine._on_tick(tick)
            engine._bar_completed[key] = True  # next bar completed
            engine._on_tick(tick)
        assert len([r for r in caplog.records if "[S1 Warmup]" in r.message]) == 2

    def test_at_threshold_no_warmup_line_and_eval_fires(
        self, engine_small_threshold, caplog
    ):
        """Behavior AT/above the threshold is unchanged: no warmup line,
        bar-completion triggers evaluation."""
        engine = engine_small_threshold
        key = engine._bar_key("XAUUSD", 15)
        engine._bars[key] = _make_bars(4)  # +1 forming bar = 5 = threshold
        engine._current_bar[key] = _make_forming_bar(
            datetime(2026, 11, 20, 7, 45, tzinfo=timezone.utc)
        )
        engine._bar_completed[key] = True

        spy = MagicMock()
        engine._evaluate_strategies = spy

        with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
            engine._on_tick(_make_tick())

        assert [r for r in caplog.records if "[S1 Warmup]" in r.message] == []
        spy.assert_called_once_with("XAUUSD")

    def test_s1_health_warmup_suffix_below_threshold(
        self, engine_small_threshold, caplog
    ):
        engine = engine_small_threshold
        engine._bars[engine._bar_key("XAUUSD", 15)] = _make_bars(3)
        with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
            engine._emit_s1_health_lines()
        recs = [r for r in caplog.records if "[S1 Health]" in r.message]
        assert len(recs) == 1
        msg = recs[0].message
        assert msg.startswith("[S1 Health] Killzone Momentum: evals=0 no_signal=0 last=")
        assert msg.endswith(" warmup=3/5"), msg

    def test_s1_health_no_suffix_at_threshold(self, engine_small_threshold, caplog):
        engine = engine_small_threshold
        engine._bars[engine._bar_key("XAUUSD", 15)] = _make_bars(5)
        with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
            engine._emit_s1_health_lines()
        msg = [r for r in caplog.records if "[S1 Health]" in r.message][0].message
        assert "warmup=" not in msg
        assert msg.startswith("[S1 Health] Killzone Momentum: evals=0 no_signal=0 last=")
        # The beats-grepped format substring is intact.
        assert "evals=%d no_signal=%d last=%.0fs ago" not in msg  # rendered, not raw
        assert " ago" in msg

    def test_s1_health_format_substring_source_unchanged(self):
        """Beats grep: the source still carries the exact format substring."""
        import inspect
        import adapters.ctrader.forward_test_engine as fte

        src = inspect.getsource(fte.ForwardTestEngine._emit_s1_health_lines)
        assert "evals=%d no_signal=%d last=%.0fs ago" in src

    def test_heartbeat_snapshot_warmup_fields(self, engine_small_threshold):
        engine = engine_small_threshold
        # Strategy below threshold, 7 recorded evals.
        engine._bars[engine._bar_key("XAUUSD", 15)] = _make_bars(2)
        engine._strategy_eval_counts["Killzone Momentum"] = 7
        health = engine.health
        assert health.strategy_evals_total == 7
        assert health.strategies_in_warmup == 1

        # Warmup complete → zero strategies in warmup, evals total kept.
        engine._bars[engine._bar_key("XAUUSD", 15)] = _make_bars(6)
        health = engine.health
        assert health.strategies_in_warmup == 0
        assert health.strategy_evals_total == 7

    def test_heartbeat_counts_each_strategy_tf(self):
        """strategies_in_warmup is PER-STRATEGY (each strategy's own tf
        bars vs the threshold), not a single global bar count."""
        with (
            patch.object(ForwardTestEngine, "_build_live_credentials", return_value=None),
            patch.object(ForwardTestEngine, "_enforce_remediation_gate", return_value=None),
        ):
            cfg = ForwardTestConfig(
                symbol="XAUUSD",
                bar_period_minutes=60,
                min_bars_for_evaluation=5,
                starting_balance=10000.0,
                strategy_timeframes={
                    "Killzone Momentum": 15,   # below threshold (2 bars)
                    "Donchian ATR Trend": 60,  # above threshold (9 bars)
                },
            )
            s1 = MagicMock(); s1.name = "Killzone Momentum"; s1.timeframe_minutes = 15
            s2 = MagicMock(); s2.name = "Donchian ATR Trend"; s2.timeframe_minutes = 60
            engine = ForwardTestEngine(config=cfg, strategies=[s1, s2])
        engine._bars[engine._bar_key("XAUUSD", 15)] = _make_bars(2)
        engine._bars[engine._bar_key("XAUUSD", 60)] = _make_bars(9)
        assert engine.health.strategies_in_warmup == 1
        engine._strategy_eval_counts["Killzone Momentum"] = 3
        engine._strategy_eval_counts["Donchian ATR Trend"] = 11
        assert engine.health.strategy_evals_total == 14

    def test_health_property_broker_cold_start_no_bars(
        self, engine_small_threshold
    ):
        """rin r1 MEDIUM-1: a freshly-built broker-mode engine has NO
        bars keyed (broker transport skips historical preloading) — the
        ``health`` property must return the seeded strategy count in
        strategies_in_warmup WITHOUT raising TypeError (len(None))."""
        engine = engine_small_threshold
        assert engine._bars == {}
        health = engine.health  # r1: TypeError: object of type 'NoneType' has no len()
        assert health.strategy_evals_total == 0
        assert health.strategies_in_warmup == 1  # the seeded strategy, below threshold

    def test_heartbeat_json_carries_live_warmup_fields(
        self, engine_small_threshold, tmp_path
    ):
        """rin r1 MEDIUM-2: the heartbeat JSON must carry the LIVE
        strategy_evals_total / strategies_in_warmup computed from the
        counters — not the mutable _health dataclass fields, which stay
        at their 0/0 defaults forever."""
        engine = engine_small_threshold
        engine._heartbeat_file = str(tmp_path / "heartbeat_trading.json")
        engine._heartbeat_pid = 4242
        engine._bars[engine._bar_key("XAUUSD", 15)] = _make_bars(2)
        engine._strategy_eval_counts["Killzone Momentum"] = 7

        engine._write_heartbeat()

        data = json.loads(Path(engine._heartbeat_file).read_text())
        assert data["strategy_evals_total"] == 7
        assert data["strategies_in_warmup"] == 1  # 2 bars < threshold 5
