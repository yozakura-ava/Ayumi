"""Blend-runner hook tests for RSI v2 B1a live emission (card 3a4b6f1a m2).

Fixture-driven, no live services: the runner is constructed with the
artifacts dir pointed at tmp_path, signals flow through the real
orchestrator pipeline (accept at confidence 0.65, reject at 0.05), and the
fill/close/rejection hooks are exercised at their resolution points.

Default-off is asserted explicitly: without the config key or env var the
runner must not create an emitter or any artifact — the broker regression
and every other suite see zero behavior change.

Note on log capture: ``setup_logging`` (invoked in BlendForwardTestRunner's
__init__) strips pre-existing ROOT handlers, which includes pytest caplog's
capture handler — so LOUD-log assertions here use a trap handler attached
directly to the target logger, immune to root-handler stripping.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

WORKTREE = Path.cwd()
SRC_FOREX_BOT = WORKTREE / "src" / "forex_bot"
if str(SRC_FOREX_BOT) not in sys.path:
    sys.path.insert(0, str(SRC_FOREX_BOT))

from forward_test.blend_runner import BlendForwardTestRunner  # noqa: E402
from rsi_v2.contract import REQUIRED_TRADE_FIELDS, validate_row  # noqa: E402

SIGNAL_TS = datetime(2026, 11, 24, 12, 15, 0, tzinfo=timezone.utc)

APP_LOGGER = "ayumi.forward_test"


# ---------------------------------------------------------------------------
# helpers (mirror test_blend_runner_signal_stats_wiring.py)
# ---------------------------------------------------------------------------
def _trap_logger(monkeypatch, name: str, level: int) -> list[logging.LogRecord]:
    """Attach a trap handler directly to ``name`` (root handlers get
    stripped by setup_logging, so caplog cannot see service records)."""
    records: list[logging.LogRecord] = []

    class _Trap(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    lg = logging.getLogger(name)
    monkeypatch.setattr(lg, "handlers", [*lg.handlers, _Trap(level=level)])
    return records


def _build_runner(tmp_path: Path, *, live_dir: Path | None = None) -> BlendForwardTestRunner:
    config = {
        "account_balance": 10_000.0,
        "risk_per_trade_pct": 0.005,
        "daily_risk_cap_pct": 0.03,
        "spread_pips": {},
        # NOTE: a real tmp path — "/dev/null" makes StatePersistence mkstemp
        # into /dev (PermissionError as non-root); that pre-existing breakage
        # is tracked as a separate [FINDING], not this card's surface.
        "state_path": str(tmp_path / "risk_state.json"),
        "stats_log_path": str(tmp_path / "signal_stats.jsonl"),
    }
    if live_dir is not None:
        config["rsi_v2_live_artifacts_dir"] = str(live_dir)
    return BlendForwardTestRunner(config=config)


def _make_signal_data(strategy_id="srmr_plus", symbol="XAUUSD", direction="LONG",
                      confidence=0.65, timestamp=None) -> dict:
    return {
        "strategy_id": strategy_id,
        "symbol": symbol,
        "direction": direction,
        "entry_price": 2000.0,
        "stop_loss": 1995.0,
        "take_profit": 2010.0,
        "confidence": confidence,
        "spread": 0.5,
        "timestamp": timestamp or SIGNAL_TS,
    }


def _rows(live_dir: Path) -> list[dict]:
    path = live_dir / "tft_trade_v1.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# default-off: zero behavior change without explicit opt-in
# ---------------------------------------------------------------------------
def test_emission_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    runner = _build_runner(tmp_path)
    assert runner._live_emission_dir == ""
    assert runner._get_live_emitter() is None
    # Unregistered close (early return path) must not conjure artifacts.
    runner.on_fill("never_registered_sig", fill_price=1.0, pnl=1.0)
    assert not (tmp_path / "tft_trade_v1.jsonl").exists()
    assert not (tmp_path / "run.json").exists()


def test_emission_enabled_via_env(tmp_path, monkeypatch):
    live_dir = tmp_path / "envlive"
    monkeypatch.setenv("RSI_V2_LIVE_ARTIFACTS_DIR", str(live_dir))
    runner = _build_runner(tmp_path)
    emitter = runner._get_live_emitter()
    assert emitter is not None
    assert (live_dir / "run.json").exists()  # run manifest written at init


# ---------------------------------------------------------------------------
# rejection verdict → row
# ---------------------------------------------------------------------------
def test_rejection_verdict_emits_live_row(tmp_path):
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path, live_dir=live_dir)
    order = runner.on_signal("srmr_plus", _make_signal_data(confidence=0.05))
    assert order.rejected

    rows = _rows(live_dir)
    assert len(rows) == 1
    row = rows[0]
    assert row["event"] == "rejection"
    assert row["verdict_source"] == "live"
    assert row["exit_reason"] == "rejected"
    assert row["rejection_reason"]
    assert row["symbol"] == "XAUUSD"
    assert row["entry_ts"] == SIGNAL_TS.isoformat()
    missing = [f for f in REQUIRED_TRADE_FIELDS if f not in row]
    assert missing == []
    validate_row(row, strict_features=False)
    # v1 book compatibility: the stats JSONL still carries the rejection row.
    stats_rows = [json.loads(line) for line in
                  (tmp_path / "signal_stats.jsonl").read_text().splitlines() if line.strip()]
    assert stats_rows and stats_rows[0]["outcome"] == "rejected"


# ---------------------------------------------------------------------------
# fill + terminal close verdicts → rows
# ---------------------------------------------------------------------------
def test_fill_and_close_verdicts_emit_rows(tmp_path):
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path, live_dir=live_dir)
    signal_data = _make_signal_data()
    order = runner.on_signal("srmr_plus", signal_data)
    assert not order.rejected
    signal_id = runner.make_signal_id(runner._adapter.adapt_signal("srmr_plus", signal_data))
    risk_amount = runner._open_positions[signal_id]["risk_amount"]

    runner.register_position_mapping("pos-77", signal_id)
    close_verdict_ts = datetime.now(timezone.utc)  # the terminal-close verdict moment
    runner.on_fill(signal_id, fill_price=2005.0, pnl=25.0)

    rows = _rows(live_dir)
    assert len(rows) == 2, f"expected fill + close rows, got {len(rows)}"
    fill_row, close_row = rows[0], rows[1]

    assert fill_row["event"] == "fill"
    assert fill_row["verdict_source"] == "live"
    assert fill_row["row_key"] == "pos-77"
    assert fill_row["trade_id"] == "live/pos-77"
    assert fill_row["entry_price"] == pytest.approx(2000.0)
    assert fill_row["exit_reason"] == "open"
    assert fill_row["risk_amount"] == pytest.approx(risk_amount)
    assert fill_row["session_at_entry"]
    validate_row(fill_row, strict_features=False)

    assert close_row["event"] == "close"
    assert close_row["verdict_source"] == "live"
    assert close_row["row_key"] == signal_id
    assert close_row["position_id"] == "pos-77"
    assert close_row["exit_reason"] == "tp_hit"
    assert close_row["outcome_r"] == pytest.approx(25.0 / risk_amount)
    assert close_row["exit_price"] == pytest.approx(2005.0)
    emitted = datetime.fromisoformat(close_row["emitted_at_utc"])
    # within-5s-of-verdict AC (manifest m2): the close row's event timestamp
    # must land within 5s of the close verdict, not of the (fixed, older)
    # entry decision timestamp.
    assert close_verdict_ts <= emitted, "row emitted before its verdict"
    assert (emitted - close_verdict_ts) <= timedelta(seconds=5)
    validate_row(close_row, strict_features=False)


def test_fill_row_exactly_once_on_reregistration(tmp_path):
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path, live_dir=live_dir)
    signal_data = _make_signal_data()
    order = runner.on_signal("srmr_plus", signal_data)
    assert not order.rejected
    signal_id = runner.make_signal_id(runner._adapter.adapt_signal("srmr_plus", signal_data))
    runner.register_position_mapping("pos-77", signal_id)
    runner.register_position_mapping("pos-77", signal_id)  # re-observed ack

    rows = _rows(live_dir)
    assert len(rows) == 1, "re-observed fill must NOT duplicate (exactly-once)"
    assert runner._live_emitter.stats()["duplicate_skips"] == 1


def test_restart_reobserve_does_not_duplicate(tmp_path):
    """Runner #1 fills pos-77; a restarted runner re-observes the same
    position — no duplicate fill row; a new position still emits."""
    live_dir = tmp_path / "live"
    runner1 = _build_runner(tmp_path, live_dir=live_dir)
    signal_data = _make_signal_data()
    order = runner1.on_signal("srmr_plus", signal_data)
    assert not order.rejected
    signal_id = runner1.make_signal_id(runner1._adapter.adapt_signal("srmr_plus", signal_data))
    runner1.register_position_mapping("pos-77", signal_id)
    assert len(_rows(live_dir)) == 1

    runner2 = _build_runner(tmp_path, live_dir=live_dir)  # simulated restart
    fake_sig = SimpleNamespace(
        strategy_id="srmr_plus", symbol="XAUUSD", direction="LONG",
        entry_price=2000.0, stop_loss=1995.0, take_profit=2010.0,
        timestamp=SIGNAL_TS, metadata={},
    )
    fake_order = SimpleNamespace(signal=fake_sig, lots=0.5)
    runner2._open_positions[signal_id] = {"order": fake_order, "risk_amount": 100.0}
    runner2.register_position_mapping("pos-77", signal_id)   # same key → deduped
    runner2.register_position_mapping("pos-88", signal_id)   # new position → row

    rows = _rows(live_dir)
    keys = sorted(r["row_key"] for r in rows)
    assert keys == ["pos-77", "pos-88"], f"restart re-observe duplicated: {keys}"
    assert runner2._live_emitter.stats()["duplicate_skips"] == 1


def test_degraded_close_after_restart_emits_outcome_less_row(tmp_path):
    """Restored-sizer close with no runner-side context (pos lost) still
    lands an honestly outcome-less close row — the v1 'server-side closes
    never get outcome lines' defect stays fixed structurally."""
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path, live_dir=live_dir)
    runner._sizer.register("restored_sig", 100.0)  # sizer state restored, runner not
    runner.on_fill("restored_sig", fill_price=0.0, pnl=-30.0)

    rows = _rows(live_dir)
    assert len(rows) == 1
    row = rows[0]
    assert row["event"] == "close"
    assert row["row_key"] == "restored_sig"
    assert row["outcome_r"] is None
    assert row["exit_reason"] == "sl_hit"
    assert row["symbol"] == "unknown"
    validate_row(row, strict_features=False)
    # v1 book compatibility: the stats outcome line was still written.
    stats_rows = [json.loads(line) for line in
                  (tmp_path / "signal_stats.jsonl").read_text().splitlines() if line.strip()]
    assert stats_rows and stats_rows[-1]["outcome"] == "sl_hit"


# ---------------------------------------------------------------------------
# LOUD-not-fatal at the hook layer
# ---------------------------------------------------------------------------
def test_hook_failure_is_loud_and_nonfatal(tmp_path, monkeypatch):
    """A poisoned emitter must not break the trading path: the rejection
    verdict still returns its order and the failure is logged at ERROR."""
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path, live_dir=live_dir)
    records = _trap_logger(monkeypatch, APP_LOGGER, logging.ERROR)

    def _poisoned():
        return SimpleNamespace(emit_rejection=lambda **kw: (_ for _ in ()).throw(
            RuntimeError("planted emitter failure")))

    monkeypatch.setattr(runner, "_get_live_emitter", _poisoned)
    order = runner.on_signal("srmr_plus", _make_signal_data(confidence=0.05))
    assert order.rejected  # the trading verdict completed
    errors = [r for r in records if r.levelno == logging.ERROR
              and "live emission hook failed" in r.getMessage()]
    assert errors, "poisoned emitter must log a visible ERROR (LOUD)"


def test_fill_without_tracked_context_skips_loudly(tmp_path, monkeypatch):
    """A resolved mapping whose tracked entry carries no order (e.g. state
    torn by a mid-trade mutation) must skip the row LOUDLY — an unresolvable
    signal id early-returns before the hook (pre-existing v1 behavior)."""
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path, live_dir=live_dir)
    records = _trap_logger(monkeypatch, APP_LOGGER, logging.WARNING)
    # 'sig-torn' resolves (raw id present) but the tracked dict has no order.
    runner._open_positions["sig-torn"] = {"risk_amount": 100.0}
    runner.register_position_mapping("pos-orphan", "sig-torn")
    assert _rows(live_dir) == []  # no honest row → no row
    warns = [r for r in records if r.levelno >= logging.WARNING
             and "no tracked blend order context" in r.getMessage()]
    assert warns, "context-less fill must log a visible WARNING (LOUD)"
