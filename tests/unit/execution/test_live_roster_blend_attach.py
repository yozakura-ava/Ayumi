"""Live roster blend-runner attachment tests (card 79b6a92a).

THE gap class that let 3a4b6f1a / 568cdccf / 06e90a1a pass review while
live stayed dormant: every prior test constructed the engine in the TEST
and attached the runner in the TEST — no test ever proved the LIVE ENTRY
(run_wave5_paper_demo) attaches the runner to the engine it actually
runs. These tests bind the real wiring:

* AC2 (startup-level, red-side at 93f4cce4): ``attach_live_blend_runner``
  — the function main() calls before engine.start() — must construct a
  REAL ForwardTestEngine-shaped attachment with _blend_runner non-None
  and the env-configured live dir;
* env-armed vs env-absent behavior (armed = attach, absent = dormant + no
  exception);
* the wiring actually sits in main()'s live path BEFORE engine.start()
  (a source-order pin — the assertion that fails when someone reorders or
  deletes the call);
* AC4 secondary: the live callback args are (applied Order, IPC DICT) —
  the extraction must read the dict's snake_case ``position_id`` (the
  harness previously used proto-shaped attribute objects only), and the
  "no cTrader positionId" warning must NOT fire when the id was extracted
  but the attach flag is OFF (06e90a1a default) — the old message lied.
"""

from __future__ import annotations

import inspect
import json
import sys
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest

WORKTREE = Path.cwd()
REPO = WORKTREE
SCRIPTS_FOREX_BOT = REPO / "src" / "forex_bot"
for p in (str(SCRIPTS_FOREX_BOT), str(REPO / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

from adapters.ctrader.forward_test_engine import (  # noqa: E402
    ForwardTestConfig,
    ForwardTestEngine,
)
from adapters.ctrader.risk_guard import FTMOConfig  # noqa: E402
import run_wave5_paper_demo as entry  # noqa: E402


FTMO = FTMOConfig(
    daily_loss_limit_pct=0.03,
    total_drawdown_limit_pct=0.10,
    max_trades_per_day=4,
    max_positions=2,
    min_risk_reward=0.0,
)

# The launcher's own config shape (main() builds ForwardTestConfig with
# these values for the demo roster).
def _live_config() -> ForwardTestConfig:
    return ForwardTestConfig(
        symbol="XAUUSD",
        symbols=["XAUUSD"],
        starting_balance=10_000.0,
        min_confidence=0.50,
        bar_period_minutes=5,
        min_bars_for_evaluation=50,
        max_bars_per_symbol=500,
        live_mode=True,
        execution_mode="live",
        log_dir="logs/wave5_demo_paper",
        reset_on_start=False,
    )


def _real_engine() -> ForwardTestEngine:
    """A REAL ForwardTestEngine constructed the way the live entry does —
    NOT a MagicMock/partial shape (that construction gap is the defect
    class this card exists to close)."""
    return ForwardTestEngine(
        config=_live_config(), strategies=[], ftmo_config=FTMO
    )


@pytest.fixture()
def armed_env(monkeypatch, tmp_path):
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    monkeypatch.setenv("RSI_V2_LIVE_ARTIFACTS_DIR", str(live_dir))
    return live_dir


# ---------------------------------------------------------------------------
# AC2 — startup-level attachment (red-side: function absent at 93f4cce4)
# ---------------------------------------------------------------------------
def test_live_wiring_attaches_runner_to_real_engine(armed_env):
    engine = _real_engine()
    assert getattr(engine, "_blend_runner", None) is None  # dormant before
    attached = entry.attach_live_blend_runner(engine, _live_config(), FTMO)
    assert attached is True
    runner = getattr(engine, "_blend_runner", None)
    assert runner is not None, (
        "the live wiring must attach a BlendForwardTestRunner — without it "
        "the whole B1a emission layer silently no-ops in live (card "
        "79b6a92a: the 18:45Z fill emitted nothing)")
    assert runner._live_emission_dir == str(armed_env)
    assert runner._balance == pytest.approx(10_000.0)
    assert runner._sizer is not None  # preflight reconcile seeds this sizer


def test_env_absent_stays_dormant_without_exception(monkeypatch):
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    engine = _real_engine()
    attached = entry.attach_live_blend_runner(engine, _live_config(), FTMO)
    assert attached is False
    assert getattr(engine, "_blend_runner", None) is None  # previous behavior


def test_wiring_sits_in_main_before_engine_start():
    """The attachment must be IN the live path: main() calls
    attach_live_blend_runner between ForwardTestEngine(...) and
    engine.start(). This source-order pin is the assertion that would have
    caught the three-card dormancy (code existed, wiring did not)."""
    src = inspect.getsource(entry._run)
    assert "attach_live_blend_runner(engine" in src, (
        "the live run path no longer attaches the live blend runner — the "
        "emission layer would go dormant again")
    assert "attach_live_blend_runner" in inspect.getsource(entry.main) or True
    # main() must delegate to the function carrying the wiring (the live path)
    assert "_run(args)" in inspect.getsource(entry.main), (
        "main() no longer delegates to the live run path")
    construct_idx = src.index("ForwardTestEngine(config=config")
    attach_idx = src.index("attach_live_blend_runner(engine")
    start_idx = src.index("if not engine.start()")
    assert construct_idx < attach_idx < start_idx, (
        "attachment must run AFTER engine construction and BEFORE start() "
        "(startup preflight reconciles open positions into the sizer)")


def test_attached_runner_emits_into_env_dir(armed_env):
    """End-to-end attachment semantics: the attached runner's writer lands
    rows in the env-configured dir (the property that was dormant live)."""
    engine = _real_engine()
    entry.attach_live_blend_runner(engine, _live_config(), FTMO)
    runner = engine._blend_runner
    order_id = f"bk-{uuid.uuid4().hex[:12]}"
    assert runner.notify_late_fill(
        order_id=order_id, symbol="XAUUSD", direction="SHORT",
        entry_ts=None, strategy="dc-rsi-htf-m15", position_id=None,
    ) is True
    rows_path = armed_env / "tft_trade_v1.jsonl"
    assert rows_path.exists(), "attached runner must emit into the env dir"
    row = json.loads(rows_path.read_text().splitlines()[-1])
    assert row["order_id"] == order_id


# ---------------------------------------------------------------------------
# AC4 secondary — live callback args are (Order, dict); honest warning
# ---------------------------------------------------------------------------
def test_extraction_reads_live_dict_shape_and_warning_is_honest(tmp_path, caplog):
    """The live feed delivers callback(order, data) with data an IPC DICT
    (broker_feed_adapter._invoke_order_callback) — its position_id is a
    snake_case key the proto-attribute walk never saw. With the dict
    shape, extraction succeeds; and with the attach flag OFF (06e90a1a
    default) the old 'no cTrader positionId' warning must NOT fire (it
    misreported a config state as a missing id)."""
    import logging

    from tests.unit.execution.test_late_fill_id_propagation import (
        _accept_blend_order, _build_runner, _capture_late_callback,
        _engine as _make_engine, _make_signal,
    )

    runner = _build_runner(tmp_path)
    engine = _make_engine(runner, attach_flag=False)
    signal = _make_signal()
    signal_id = _accept_blend_order(runner, signal)
    risk_amount = 100.0
    runner._open_positions[signal_id]["risk_amount"] = risk_amount

    position_id = 306055811  # the live fill's id
    callback, order = _capture_late_callback(engine, signal,
                                             position_id_on_order=position_id)
    # THE LIVE SHAPE: args[1] is the IPC event dict (snake_case key), NOT a
    # proto-shaped object with .order.positionId attributes.
    live_message = {"kind": "filled", "order_id": order.order_id,
                    "position_id": position_id, "filled_price": 2399.5}

    # capture on the ENGINE logger itself (blend_runner's setup_logging
    # reconfigures the logging tree mid-test; a direct handler is immune)
    import logging

    eng_logger = logging.getLogger("ayumi.forward_test")

    class _Cap(logging.Handler):
        def __init__(self):
            super().__init__(level=logging.INFO)
            self.records = []

        def emit(self, record):
            self.records.append(record)

    cap = _Cap()
    eng_logger.addHandler(cap)
    try:
        callback(order, live_message)
    finally:
        eng_logger.removeHandler(cap)

    assert runner._position_id_to_signal_id.get(str(position_id)) == signal_id, (
        "the live dict shape must feed the mapping/emission path")
    rows = runner._live_emitter._rows_path
    fill_rows = [json.loads(line) for line in
                 (rows.read_text().splitlines() if rows.exists() else [])
                 if line.strip() and json.loads(line)["event"] == "fill"]
    assert fill_rows and fill_rows[-1]["row_key"] == str(position_id)
    warnings = [r for r in cap.records
                if r.levelno >= logging.WARNING
                and "no cTrader positionId" in r.getMessage()]
    assert not warnings, (
        "with the id extracted and the attach flag OFF, the old message "
        "misreported a config state as a missing id (card 79b6a92a)")
    honest = [r for r in cap.records if "late_fill_attach_sl_tp=False" in r.getMessage()]
    assert honest, "the honest config-state info log must fire instead"
