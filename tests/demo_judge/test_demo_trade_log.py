"""Unit tests for the wave-5 demo trade log + demo-judge config/gate (card 8a5394f9).

Pure-module tests only — no engine construction here (see
test_demo_engine_wiring.py for the engine integration tests).

DELEG-REF: 8a5394f9-e51f-4bc6-8887-8a46c2221b8c
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from forex_bot.demo_judge import (
    CONFIG_PATH_ENV,
    DEFAULTS,
    DemoRuntime,
    DemoTradeLog,
    append_jsonl,
    demo_gate,
    init_demo_runtime,
    load_demo_config,
    trade_close_event,
    trade_fill_event,
    utc_now_iso,
)

FROZEN_KEYS = [
    "ts",
    "event",
    "strategy",
    "symbol",
    "side",
    "lots",
    "entry",
    "exit",
    "pnl_usd",
    "balance_after",
    "position_id",
    "signal_id",
]


def _fake_result(ts: datetime) -> SimpleNamespace:
    return SimpleNamespace(
        order=SimpleNamespace(order_id="ORD_1"),
        position=SimpleNamespace(
            position_id="POS_1",
            volume=0.11,
            entry_price=2345.6,
            symbol="XAUUSD",
        ),
        signal=SimpleNamespace(
            strategy_id="kc-mom-m15-x",
            direction=SimpleNamespace(value="long"),
            timestamp=ts,
        ),
    )


def _fake_position(pnl: float | None = -12.5) -> SimpleNamespace:
    return SimpleNamespace(
        position_id="POS_1",
        symbol="XAUUSD",
        direction=SimpleNamespace(value="short"),
        volume=0.11,
        entry_price=2345.6,
        closed_price=2333.1,
        closed_pnl=pnl,
        closed_at=datetime(2026, 11, 2, 14, 30, tzinfo=timezone.utc),
    )


class TestFrozenSchema:
    def test_fill_event_keys_exact(self):
        ts = datetime(2026, 11, 2, 14, 0, tzinfo=timezone.utc)
        row = trade_fill_event(_fake_result(ts))
        assert list(row.keys()) == FROZEN_KEYS

    def test_close_event_keys_exact(self):
        row = trade_close_event(_fake_position(), strategy="kc-mom-m15-x")
        assert list(row.keys()) == FROZEN_KEYS

    def test_fill_event_values(self):
        ts = datetime(2026, 11, 2, 14, 0, tzinfo=timezone.utc)
        row = trade_fill_event(_fake_result(ts))
        assert row["event"] == "fill"
        assert row["strategy"] == "kc-mom-m15-x"
        assert row["symbol"] == "XAUUSD"
        assert row["side"] == "buy"  # long → buy per frozen schema
        assert row["lots"] == pytest.approx(0.11)
        assert row["entry"] == pytest.approx(2345.6)
        assert row["exit"] is None
        assert row["pnl_usd"] is None
        assert row["balance_after"] is None
        assert row["position_id"] == "POS_1"
        assert row["signal_id"] == "kc-mom-m15-x_1793628000.0"  # engine formula
        assert row["ts"] == "2026-11-02T14:00:00+00:00"

    def test_close_event_values(self):
        row = trade_close_event(_fake_position(), strategy="kc-mom-m15-x")
        assert row["event"] == "close"
        assert row["side"] == "sell"  # short → sell
        assert row["exit"] == pytest.approx(2333.1)
        assert row["pnl_usd"] == pytest.approx(-12.5)
        assert row["ts"] == "2026-11-02T14:30:00+00:00"
        assert row["signal_id"] is None

    def test_close_event_null_pnl(self):
        row = trade_close_event(_fake_position(pnl=None), strategy="s")
        assert row["pnl_usd"] is None

    def test_neutral_direction_is_unknown_not_wrong(self):
        pos = _fake_position()
        pos.direction = SimpleNamespace(value="neutral")
        row = trade_close_event(pos, strategy="s")
        assert row["side"] == "unknown"

    def test_naive_timestamp_gets_utc(self):
        pos = _fake_position()
        pos.closed_at = datetime(2026, 11, 2, 14, 30)  # naive
        row = trade_close_event(pos, strategy="s")
        assert row["ts"].endswith("+00:00")


class TestDemoTradeLog:
    def test_append_writes_jsonl(self, tmp_path: Path):
        path = str(tmp_path / "nested" / "trades.jsonl")
        log = DemoTradeLog(path)
        ts = datetime(2026, 11, 2, 14, 0, tzinfo=timezone.utc)
        log.append(trade_fill_event(_fake_result(ts)))
        log.append(trade_close_event(_fake_position(), strategy="kc"))
        lines = Path(path).read_text().strip().splitlines()
        assert len(lines) == 2
        first, second = json.loads(lines[0]), json.loads(lines[1])
        assert first["event"] == "fill"
        assert second["event"] == "close"
        assert list(first.keys()) == FROZEN_KEYS

    def test_append_jsonl_creates_parents(self, tmp_path: Path):
        path = str(tmp_path / "a" / "b" / "c.jsonl")
        append_jsonl(path, {"x": 1})
        assert json.loads(Path(path).read_text().strip()) == {"x": 1}


class TestConfig:
    def test_missing_file_returns_defaults(self, tmp_path: Path):
        cfg = load_demo_config(str(tmp_path / "nope.yaml"))
        assert cfg["baseline_usd"] == 10000.0
        assert cfg["trades_path"] == "logs/wave5_demo_paper/trades.jsonl"
        assert cfg["heartbeat_path"] == "logs/wave5_demo_paper/heartbeat.json"
        assert cfg["rules"]["r1_consec_losing_days"] == 5

    def test_yaml_deep_merges_rules(self, tmp_path: Path):
        cfgfile = tmp_path / "demo_judge.yaml"
        cfgfile.write_text(
            "baseline_usd: 25000.0\nrules:\n  r1_consec_losing_days: 3\n"
        )
        cfg = load_demo_config(str(cfgfile))
        assert cfg["baseline_usd"] == 25000.0
        assert cfg["rules"]["r1_consec_losing_days"] == 3
        assert cfg["rules"]["r2_strategy_dd_pct"] == DEFAULTS["rules"]["r2_strategy_dd_pct"]

    def test_env_override_path(self, tmp_path: Path, monkeypatch):
        cfgfile = tmp_path / "other.yaml"
        cfgfile.write_text("enabled: false\n")
        monkeypatch.setenv(CONFIG_PATH_ENV, str(cfgfile))
        cfg = load_demo_config()  # no explicit path → env
        assert cfg["enabled"] is False


class TestGate:
    def _cfg(self, **over):
        cfg = dict(DEFAULTS)
        cfg.update(over)
        return cfg

    def test_wave5_context_activates(self):
        config = SimpleNamespace(live_mode=True, log_dir="logs/wave5_demo_paper")
        assert demo_gate(config, blend_mode=False, cfg=self._cfg()) is True

    def test_blend_engine_never_activates(self):
        config = SimpleNamespace(live_mode=True, log_dir="logs/wave5_demo_paper")
        assert demo_gate(config, blend_mode=True, cfg=self._cfg()) is False

    def test_paper_mode_never_activates(self):
        config = SimpleNamespace(live_mode=False, log_dir="logs/wave5_demo_paper")
        assert demo_gate(config, blend_mode=False, cfg=self._cfg()) is False

    def test_other_log_dir_never_activates(self):
        config = SimpleNamespace(live_mode=True, log_dir="logs/trades")
        assert demo_gate(config, blend_mode=False, cfg=self._cfg()) is False

    def test_log_dir_check_disableable(self):
        config = SimpleNamespace(live_mode=True, log_dir="logs/trades")
        assert demo_gate(config, blend_mode=False, cfg=self._cfg(require_log_dir=None)) is True

    def test_disabled_config_never_activates(self):
        config = SimpleNamespace(live_mode=True, log_dir="logs/wave5_demo_paper")
        assert demo_gate(config, blend_mode=False, cfg=self._cfg(enabled=False)) is False


class TestRuntime:
    @staticmethod
    def _tmp_cfg(tmp_path: Path) -> dict:
        cfg = load_demo_config(str(tmp_path / "nope.yaml"))
        for key in ("trades_path", "heartbeat_path", "state_path", "receipts_path", "disable_path", "meta_path"):
            fallback = tmp_path / f"{key.split('_')[0]}.json"
            cfg[key] = str(fallback if key != "trades_path" else tmp_path / "trades.jsonl")
        return cfg

    def test_runtime_wires_frozen_paths(self, tmp_path: Path):
        cfg = self._tmp_cfg(tmp_path)
        runtime = init_demo_runtime(cfg)
        assert isinstance(runtime, DemoRuntime)
        assert runtime.heartbeat_path == str(tmp_path / "heartbeat.json")
        assert runtime.trade_log.path == str(tmp_path / "trades.jsonl")
        assert runtime.judge.state_path == cfg["state_path"]

    def test_runtime_on_fill_and_close_append(self, tmp_path: Path):
        cfg = self._tmp_cfg(tmp_path)
        runtime = init_demo_runtime(cfg)
        ts = datetime(2026, 11, 2, 14, 0, tzinfo=timezone.utc)
        runtime.on_fill(_fake_result(ts), now=ts)
        runtime.on_close(_fake_position(), strategy="kc", now=ts)
        lines = Path(cfg["trades_path"]).read_text().strip().splitlines()
        assert [json.loads(line)["event"] for line in lines] == ["fill", "close"]
        # m2: the judge ingests close events too — state lands in tmp, not repo
        assert Path(cfg["state_path"]).exists()

    def test_utc_now_iso_is_tz_aware(self):
        assert utc_now_iso().endswith("+00:00")
