"""Late-fill SL/TP attach flag wiring (card eb92edda).

Covers:
1. ``late_fill_attach_sl_tp`` plumbs from the roster yaml through
   ``run_wave5_paper_demo`` into ``ForwardTestConfig`` (default False =
   today's behavior, like ``kill_switch_enforce``).
2. Both demo rosters set the key true (AC4).
3. Flag ON: a late fill attaches the signal's SL/TP through the existing
   amend branch exactly once (AC2), and the deferred verify is NOT also
   scheduled on the success path (AC3 / guard G6 — the attach arm and the
   deferred verify are the two arms of one if/elif).
4. Flag OFF (or key unset): no amend, today's INFO line, deferred verify
   scheduled (AC1 / guard G3).
5. Startup line: LATE-FILL ATTACH ON / OFF per roster (Scope 3 / guard G4).
6. Flag ON + attach failure (amend returns False, or raises): the deferred
   server-truth SL verify is still scheduled and the log says SL/TP were
   NOT attached (Scope 6 / AC5 / guard G5).
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml
from adapters.ctrader.forward_test_engine import ForwardTestConfig

_REPO_ROOT = Path(__file__).resolve().parents[4]
_LAUNCHER = _REPO_ROOT / "src" / "forex_bot" / "run_wave5_paper_demo.py"


# ---------------------------------------------------------------------------
# Scaffold: minimal engine like tests/unit/execution/test_late_fill_positionid.py
# ---------------------------------------------------------------------------


def _make_engine(*, attach: bool | None) -> MagicMock:
    """Engine scaffold; ``attach=None`` leaves the config key UNSET."""
    from adapters.ctrader.forward_test_engine import ForwardTestEngine

    with patch.object(ForwardTestEngine, "__init__", return_value=None):
        engine = ForwardTestEngine.__new__(ForwardTestEngine)
        engine._lock = MagicMock()
        engine._market_feed = MagicMock()
        engine._pending_outcome_keys = set()
        engine._live_fill_count = 0
        engine._health = MagicMock()
        engine._health.signals_traded = 0
        engine._health.signals_pending = 0
        engine._health.signals_failed_live = 0
        engine._correlation_gate = None
        engine._post_fill_sl_lock = threading.Lock()
        engine._post_fill_sl_verified = set()
        if attach is None:
            engine._config = SimpleNamespace(ladder_variant=None)
        else:
            engine._config = SimpleNamespace(
                late_fill_attach_sl_tp=attach, ladder_variant=None
            )
        engine._ladder = None
        engine._blend_runner = None

        verify_calls: list[tuple[int, str]] = []

        def _record_verify(position_id, order_id):
            verify_calls.append((position_id, order_id))

        engine._schedule_post_fill_sl_verify = _record_verify
        engine._verify_calls = verify_calls
    return engine


def _make_signal():
    from adapters.ctrader.models import CTraderTradeSignal, TradeDirection

    return CTraderTradeSignal(
        symbol="GBPUSD",
        direction=TradeDirection.LONG,
        entry_price=1.25000,
        stop_loss=1.24500,
        take_profit_1=1.26000,
        take_profit_2=1.27000,
        take_profit_3=1.28000,
        volume=0.1,
        confidence=0.70,
        rationale="test_signal",
    )


def _fire_late_fill(engine, *, position_id=1234567, order_id="ord-001"):
    """Register the late-fill callbacks and fire one execution event."""
    feed = engine._market_feed
    feed.register_order_callbacks_atomic = None
    registered: dict = {}
    feed.register_callback.side_effect = lambda name, fn: registered.update({name: fn})

    order = MagicMock()
    order.order_id = order_id
    engine._register_late_fill_callbacks(order, _make_signal(), "test_strategy")

    cb_order = MagicMock()
    cb_order.order_id = order_id
    cb_order.position_id = None
    message = MagicMock()
    message.order = MagicMock()
    message.order.positionId = position_id
    message.position = MagicMock()
    message.position.positionId = None
    message.deal = MagicMock()
    message.deal.positionId = None
    registered["on_order_filled"](cb_order, message)
    return feed


# ---------------------------------------------------------------------------
# AC1 / guard G1 — yaml key reaches the config; unset means False
# ---------------------------------------------------------------------------


def test_config_default_false():
    assert ForwardTestConfig().late_fill_attach_sl_tp is False


def test_launcher_plumbs_key_from_roster_cfg():
    """The launcher must read the roster key into ForwardTestConfig.

    The G1 defect (``late_fill_attach_sl_tp=False`` unconditionally, or no
    plumbing at all) fails this: the exact wiring expression must be present
    inside the launcher's ``ForwardTestConfig(`` call.
    """
    source = _LAUNCHER.read_text(encoding="utf-8")
    call = source.split("config = ForwardTestConfig(", 1)[1]
    assert 'late_fill_attach_sl_tp=bool(roster_cfg.get("late_fill_attach_sl_tp", False))' in call


@pytest.mark.parametrize("raw", ["true", "false"])
def test_yaml_bool_values_roundtrip(tmp_path, raw):
    """Both values reach the config expression as proper bools (guard G1)."""
    roster_cfg = yaml.safe_load(f"late_fill_attach_sl_tp: {raw}\n")
    value = bool(roster_cfg.get("late_fill_attach_sl_tp", False))
    assert value is (raw == "true")


@pytest.mark.parametrize(
    "raw,expected",
    [("yes", True), ("0", False), ("1", True), ("null", False), ('"false"', True)],
)
def test_non_bool_key_cannot_crash_startup(tmp_path, raw, expected):
    """Rule 31: a non-bool yaml value cannot crash the launcher at startup.

    The launcher coerces with ``bool(...)`` — a scalar (string/int/None) can
    only evaluate True or False, never raise, so a malformed key degrades to
    an on/off posture rather than a failed roster boot.
    """
    roster_cfg = yaml.safe_load(f"late_fill_attach_sl_tp: {raw}\n")
    assert bool(roster_cfg.get("late_fill_attach_sl_tp", False)) is expected


def test_unset_key_reads_false():
    roster_cfg = yaml.safe_load("account: ACCT_X\n")
    assert bool(roster_cfg.get("late_fill_attach_sl_tp", False)) is False


def test_unset_config_key_defaults_false_in_engine():
    """The flag-OFF arm reads the flag with getattr(..., False): a config
    object without the attribute must behave exactly like False (guard G3)."""
    engine = _make_engine(attach=None)
    feed = MagicMock()
    feed.resolve_symbol_id.return_value = 2
    feed.amend_sl_tp.return_value = True
    engine._market_feed = feed
    _fire_late_fill(engine)
    feed.amend_sl_tp.assert_not_called()
    assert len(engine._verify_calls) == 1


# ---------------------------------------------------------------------------
# AC2 / guard G2 — flag on attaches the signal's SL/TP exactly once
# guard G6 — success path does NOT also schedule the deferred verify
# ---------------------------------------------------------------------------


def test_flag_on_attaches_signal_sl_tp_exactly_once():
    engine = _make_engine(attach=True)
    feed = MagicMock()
    feed.resolve_symbol_id.return_value = 2
    feed.amend_sl_tp.return_value = True
    engine._market_feed = feed
    _fire_late_fill(engine, position_id=4242)

    feed.amend_sl_tp.assert_called_once()
    args, kwargs = feed.amend_sl_tp.call_args
    assert args[0] == 4242
    assert args[1] == pytest.approx(1.24500)  # the signal's stop_loss
    assert args[2] == pytest.approx(1.26000)  # the signal's take_profit_1
    assert kwargs.get("symbol_id") == 2
    # AC3 / G6: a successful attach must not also schedule the verify.
    assert engine._verify_calls == []


def test_flag_off_is_todays_behavior(caplog):
    """Flag OFF: no amend, the INFO line, the deferred verify scheduled."""
    engine = _make_engine(attach=False)
    feed = MagicMock()
    feed.resolve_symbol_id.return_value = 2
    feed.amend_sl_tp.return_value = True
    engine._market_feed = feed
    with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
        _fire_late_fill(engine, position_id=777)
    feed.amend_sl_tp.assert_not_called()
    assert len(engine._verify_calls) == 1
    assert any(
        "Late SL/TP amend disabled (late_fill_attach_sl_tp=False)" in r.getMessage()
        for r in caplog.records
    ), "the flag-OFF INFO line text must stay exactly as today"


# ---------------------------------------------------------------------------
# Scope 6 / AC5 / guard G5 — failed attach falls through to the verify
# ---------------------------------------------------------------------------


def test_flag_on_amend_returns_false_schedules_verify(caplog):
    engine = _make_engine(attach=True)
    feed = MagicMock()
    feed.resolve_symbol_id.return_value = 2
    feed.amend_sl_tp.return_value = False  # every attempt refused
    engine._market_feed = feed
    with caplog.at_level(logging.WARNING, logger="ayumi.forward_test"):
        _fire_late_fill(engine, position_id=5150)
    assert feed.amend_sl_tp.call_count == 3  # bounded retry unchanged
    assert len(engine._verify_calls) == 1
    assert engine._verify_calls[0] == (5150, "ord-001")
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("SL/TP NOT attached" in w for w in warnings), warnings
    assert not any("non-fatal" in w.lower() for w in warnings), (
        "the false 'non-fatal' wording must be gone"
    )
    assert not any("remains on TP1" in w for w in warnings), warnings


def test_flag_on_amend_raises_schedules_verify(caplog):
    engine = _make_engine(attach=True)
    feed = MagicMock()
    feed.resolve_symbol_id.return_value = 2
    feed.amend_sl_tp.side_effect = RuntimeError("broker blew up")
    engine._market_feed = feed
    with caplog.at_level(logging.WARNING, logger="ayumi.forward_test"):
        _fire_late_fill(engine, position_id=6161)
    assert len(engine._verify_calls) == 1
    assert engine._verify_calls[0] == (6161, "ord-001")
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("SL/TP NOT attached" in w for w in warnings), warnings


# ---------------------------------------------------------------------------
# Follow-up 1b — flag ON, attach not attempted (precondition missing):
# the truthful log + exactly one verify (Scope 6, "log the truth")
# ---------------------------------------------------------------------------


def test_flag_on_no_market_feed_truthful_log_and_verify(caplog):
    """Flag ON + market feed missing: attach NOT attempted, message says why,
    verify scheduled exactly once (never the False flag text)."""
    engine = _make_engine(attach=True)
    feed = MagicMock()
    feed.resolve_symbol_id.return_value = 2
    engine._market_feed = feed
    # Register the callbacks through a feed, then take the feed away so the
    # attach arm's precondition (self._market_feed is not None) fails at
    # event time — exactly the live shape.
    feed.register_order_callbacks_atomic = None
    registered: dict = {}
    feed.register_callback.side_effect = lambda name, fn: registered.update({name: fn})
    order = MagicMock()
    order.order_id = "ord-nofeed"
    engine._register_late_fill_callbacks(order, _make_signal(), "test_strategy")
    engine._market_feed = None

    cb_order = MagicMock()
    cb_order.order_id = "ord-nofeed"
    cb_order.position_id = None
    message = MagicMock()
    message.order = MagicMock()
    message.order.positionId = 31337
    message.position = MagicMock()
    message.position.positionId = None
    message.deal = MagicMock()
    message.deal.positionId = None

    with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
        registered["on_order_filled"](cb_order, message)

    messages = [r.getMessage() for r in caplog.records]
    truthful = [m for m in messages if "late_fill_attach_sl_tp=true" in m]
    assert truthful, messages
    assert any(
        "NOT attempted" in m and "market feed" in m and "verification" in m
        for m in truthful
    ), truthful
    assert not any("late_fill_attach_sl_tp=False" in m for m in messages), messages
    assert len(engine._verify_calls) == 1


def test_flag_on_no_take_profit_1_truthful_log_and_verify(caplog):
    """Flag ON + first take-profit missing: attach NOT attempted, message
    says the missing precondition, verify scheduled exactly once."""
    from adapters.ctrader.models import TradeDirection

    engine = _make_engine(attach=True)
    feed = MagicMock()
    feed.resolve_symbol_id.return_value = 2
    feed.amend_sl_tp.return_value = True
    engine._market_feed = feed

    signal = _make_signal()
    signal.take_profit_1 = None  # first take-profit missing
    assert signal.stop_loss is not None  # the elif precondition
    assert signal.direction in (TradeDirection.LONG, TradeDirection.SHORT)

    feed.register_order_callbacks_atomic = None
    registered: dict = {}
    feed.register_callback.side_effect = lambda name, fn: registered.update({name: fn})
    order = MagicMock()
    order.order_id = "ord-notp"
    engine._register_late_fill_callbacks(order, signal, "test_strategy")

    cb_order = MagicMock()
    cb_order.order_id = "ord-notp"
    cb_order.position_id = None
    message = MagicMock()
    message.order = MagicMock()
    message.order.positionId = 31338
    message.position = MagicMock()
    message.position.positionId = None
    message.deal = MagicMock()
    message.deal.positionId = None

    with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
        registered["on_order_filled"](cb_order, message)

    feed.amend_sl_tp.assert_not_called()
    messages = [r.getMessage() for r in caplog.records]
    truthful = [m for m in messages if "late_fill_attach_sl_tp=true" in m]
    assert truthful, messages
    assert any(
        "NOT attempted" in m and "first take-profit" in m and "verification" in m
        for m in truthful
    ), truthful
    assert not any("late_fill_attach_sl_tp=False" in m for m in messages), messages
    assert len(engine._verify_calls) == 1


# ---------------------------------------------------------------------------
# Scope 3 / AC4 / guard G4 — the startup line; slot yamls set the key true
# ---------------------------------------------------------------------------


def test_slot_yamls_set_key_true():
    for rel in (
        "config/engines/slot-a/demo-roster.yaml",
        "config/engines/slot-b/demo-roster.yaml",
    ):
        cfg = yaml.safe_load((_REPO_ROOT / rel).read_text(encoding="utf-8"))
        assert cfg.get("late_fill_attach_sl_tp") is True, rel


def _real_engine(tmp_path, *, attach: bool):
    from adapters.ctrader.forward_test_engine import ForwardTestEngine

    with (
        patch.object(ForwardTestEngine, "_build_live_credentials", return_value=None),
        patch.object(ForwardTestEngine, "_enforce_remediation_gate", return_value=None),
    ):
        cfg = ForwardTestConfig(
            symbol="EURUSD",
            symbols=["EURUSD"],
            bar_period_minutes=5,
            min_bars_for_evaluation=50,
            log_dir=str(tmp_path),
            kill_switch_state_dir=str(tmp_path / "kill_switches"),
            late_fill_attach_sl_tp=attach,
        )
        stg = MagicMock()
        stg.name = "Killzone Momentum"
        stg.timeframe_minutes = 5
        return ForwardTestEngine(config=cfg, strategies=[stg])


@pytest.mark.parametrize("attach,needle", [(True, "LATE-FILL ATTACH ON"), (False, "LATE-FILL ATTACH OFF")])
def test_startup_line_prints_per_roster(tmp_path, caplog, attach, needle):
    with caplog.at_level(logging.INFO, logger="ayumi.forward_test"):
        _real_engine(tmp_path, attach=attach)
    assert any(needle in r.getMessage() for r in caplog.records), (
        [r.getMessage() for r in caplog.records]
    )


# ---------------------------------------------------------------------------
# AC3 (file and line is proven in the handoff; this is the behavioral twin)
# ---------------------------------------------------------------------------


def test_arms_are_the_two_sides_of_one_if_elif():
    """Source proof: the attach arm's ``if`` and the verify arm's ``elif``
    are one statement, so no position can be handled by both."""
    engine_src = (
        _REPO_ROOT / "src" / "forex_bot" / "adapters" / "ctrader" / "forward_test_engine.py"
    ).read_text(encoding="utf-8")
    attach_arm = engine_src.index("Late SL/TP attached to position")
    verify_arm = engine_src.index("Late SL/TP amend disabled (late_fill_attach_sl_tp=False)")
    between = engine_src[attach_arm:verify_arm]
    # the only statement joining the two arms is the flag-OFF elif condition
    joining = (
        "elif rv_status == LiveExecutionStatus.FILLED and signal.stop_loss is not None:"
    )
    assert between.count(joining) == 1
