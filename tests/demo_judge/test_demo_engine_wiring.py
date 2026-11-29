"""Engine-integration tests for the wave-5 demo-judge wiring (card 8a5394f9).

Constructs the real ForwardTestEngine (no start(), no feed, no trading) and
asserts the activation gate, the fill/close trades.jsonl hooks, and the
m2 bar-close evaluation + disabled-strategy signal skip. All runs chdir into
tmp_path so nothing lands in the repo.

DELEG-REF: 8a5394f9-e51f-4bc6-8887-8a46c2221b8c
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import adapters.ctrader.forward_test_engine as fe
import pytest
from adapters.ctrader.forward_test_engine import ForwardTestConfig, ForwardTestEngine

from forex_bot.demo_judge import DEMO_LOG_DIR, atomic_write_json

TS = datetime(2026, 11, 2, 14, 0, tzinfo=timezone.utc)


def _wave5_config() -> ForwardTestConfig:
    return ForwardTestConfig(
        symbol="XAUUSD",
        live_mode=True,
        log_dir=DEMO_LOG_DIR,
        bar_period_minutes=15,
    )


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path: Path, monkeypatch):
    # No config file in tmp → defaults; cwd isolation keeps any relative
    # writes inside tmp_path, never the repo.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AYUMI_DEMO_JUDGE_CONFIG", str(tmp_path / "no-config.yaml"))


def _fake_result() -> SimpleNamespace:
    return SimpleNamespace(
        order=SimpleNamespace(order_id="ORD_1"),
        position=SimpleNamespace(
            position_id="POS_9",
            volume=0.11,
            entry_price=2345.6,
            symbol="XAUUSD",
        ),
        signal=SimpleNamespace(
            strategy_id="kc-mom-m15-x",
            direction=SimpleNamespace(value="long"),
            timestamp=TS,
        ),
    )


def _fake_position() -> SimpleNamespace:
    return SimpleNamespace(
        position_id="POS_9",
        symbol="XAUUSD",
        direction=SimpleNamespace(value="short"),
        volume=0.11,
        entry_price=2345.6,
        closed_price=2333.1,
        closed_pnl=-12.5,
        closed_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc),
    )


@pytest.fixture
def _no_db_write(monkeypatch):
    # The close hook path in the engine also tries trading.db; stub it so
    # the test never touches sqlite.
    import data.trading_db as trading_db

    monkeypatch.setattr(trading_db, "insert_closed_trade", lambda **kw: None)


class TestActivationGate:
    def test_wave5_engine_activates_and_overrides_heartbeat(self):
        engine = ForwardTestEngine(config=_wave5_config(), strategies=[])
        assert engine._demo_judge is not None
        assert engine._heartbeat_file == f"{DEMO_LOG_DIR}/heartbeat.json"
        assert engine._demo_judge.trade_log.path == f"{DEMO_LOG_DIR}/trades.jsonl"

    def test_paper_engine_keeps_legacy_heartbeat(self):
        config = ForwardTestConfig(symbol="XAUUSD", live_mode=False)
        engine = ForwardTestEngine(config=config, strategies=[])
        assert engine._demo_judge is None
        # conftest's _isolate_heartbeat monkeypatches the module constant,
        # so compare against the live module attribute (the invariant is
        # "whatever the legacy constant currently is", never the wave-5 path).
        assert engine._heartbeat_file == fe._HEARTBEAT_FILE
        assert "wave5_demo_paper" not in engine._heartbeat_file

    def test_blend_engine_keeps_legacy_heartbeat(self):
        engine = ForwardTestEngine(config=_wave5_config(), strategies=[], blend_mode=True)
        assert engine._demo_judge is None
        assert engine._heartbeat_file == fe._HEARTBEAT_FILE
        assert "wave5_demo_paper" not in engine._heartbeat_file


class TestTradesHooks:
    def test_fill_and_close_hooks_write_frozen_schema(self, _no_db_write):
        engine = ForwardTestEngine(config=_wave5_config(), strategies=[])
        engine._on_trade_executed(_fake_result())  # sets position→signal map
        engine._on_position_closed(_fake_position())

        lines = Path(f"{DEMO_LOG_DIR}/trades.jsonl").read_text().strip().splitlines()
        assert len(lines) == 2
        fill, close = json.loads(lines[0]), json.loads(lines[1])
        assert fill["event"] == "fill"
        assert fill["strategy"] == "kc-mom-m15-x"
        assert fill["side"] == "buy"
        assert close["event"] == "close"
        # strategy attribution resolved through the engine's position→signal map
        assert close["strategy"] == "kc-mom-m15-x"
        assert close["pnl_usd"] == pytest.approx(-12.5)

    def test_disabled_runtime_hooks_are_noops(self, _no_db_write):
        engine = ForwardTestEngine(config=_wave5_config(), strategies=[])
        engine._demo_judge = None  # simulate fail-safe init path
        engine._on_trade_executed(_fake_result())
        engine._on_position_closed(_fake_position())
        assert not Path(f"{DEMO_LOG_DIR}/trades.jsonl").exists()

    def test_broken_runtime_never_raises_into_engine(self):
        engine = ForwardTestEngine(config=_wave5_config(), strategies=[])

        class _Boom:
            def on_fill(self, *_a, **_k):
                raise RuntimeError("boom")

            def on_close(self, *_a, **_k):
                raise RuntimeError("boom")

        engine._demo_judge = _Boom()
        # Must not raise — demo failures are non-fatal by contract.
        engine._on_trade_executed(_fake_result())
        engine._on_position_closed(_fake_position())


class TestDemoJudgeBarCloseAndSkip:
    """m2: bar-close judge evaluation + disabled-strategy signal skip.

    Drives the real ``_evaluate_strategies`` path with a stubbed live adapter
    and 50 seeded bars (the configured evaluation minimum). The disabled
    strategy's signal must be skipped BEFORE the live-fire gates (guard is
    the first statement in the per-signal loop), so nothing downstream runs.
    """

    @staticmethod
    def _stub_strategy(name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name)

    @staticmethod
    def _stub_adapter(signals: list[SimpleNamespace]) -> SimpleNamespace:
        calls: list[dict] = []

        def _evaluate(states, spread=0.0, bid=0.0, ask=0.0):
            calls.append({"symbols": list(states.keys()), "spread": spread})
            return signals

        return SimpleNamespace(evaluate_all_strategies=_evaluate, calls=calls)

    @staticmethod
    def _signal(cid: str) -> SimpleNamespace:
        return SimpleNamespace(
            strategy_id=cid,
            direction=SimpleNamespace(value="long"),
            volume=0.11,
            symbol="XAUUSD",
            entry_price=2345.6,
            confidence=0.9,
        )

    def _seed_bars(self, engine, count: int = 50):
        from adapters.ctrader.forward_test_engine import Bar

        key = engine._bar_key("XAUUSD", 15)
        engine._bars[key] = [
            Bar(
                time=datetime(2026, 11, 2, hour % 24, 0, tzinfo=timezone.utc),
                open=2345.0,
                high=2346.0,
                low=2344.0,
                close=2345.0,
                volume=100.0,
            )
            for hour in range(count)
        ]

    def test_disabled_strategy_signal_is_skipped(self):
        cid = "kc-mom-m15-x"
        strategy = self._stub_strategy(cid)
        adapter = self._stub_adapter([self._signal(cid)])
        engine = ForwardTestEngine(config=_wave5_config(), strategies=[strategy])
        engine._live_adapter = adapter
        assert engine._demo_judge is not None

        # Human/orchestrator-style manual disable via disable.json
        atomic_write_json("data/demo_judge/disable.json", [cid])

        self._seed_bars(engine, 50)
        engine._evaluate_strategies("XAUUSD")

        # bar-close hook refreshed the cache and rules evaluated without error
        assert engine._demo_judge.is_disabled(cid)
        # the skip guard fired before any downstream signal handling
        assert engine._health.signals_traded == 0
        assert adapter.calls  # the adapter WAS consulted for the strategy

    def test_bar_close_evaluates_rules_without_disable_file(self):
        cid = "kc-mom-m15-x"
        strategy = self._stub_strategy(cid)
        adapter = self._stub_adapter([self._signal(cid)])
        engine = ForwardTestEngine(config=_wave5_config(), strategies=[strategy])
        engine._live_adapter = adapter

        self._seed_bars(engine, 50)
        engine._evaluate_strategies("XAUUSD")

        # No disable file, no rule triggers -> signal passes the guard and
        # reaches the live-fire gates (which may reject the stub signal —
        # irrelevant here; what matters is the demo layer stayed out of the way
        # and did not disable anything).
        assert not engine._demo_judge.is_disabled(cid)
        assert not Path("data/demo_judge/disable.json").exists()
