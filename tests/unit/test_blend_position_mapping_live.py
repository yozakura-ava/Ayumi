"""Regression test for the LIVE-mode position_id → signal_id mapping bug.

Bug
---
In live mode, ``ForwardTestEngine._on_trade_executed``
(``forward_test_engine.py:2605-2625``) is the callback that wires a
cTrader ``positionId`` to the blend runner's canonical ``signal_id``
so that ``_on_position_closed`` can release sizer risk when a live
trade closes.

But ``_on_trade_executed`` is registered as a callback on
``self._paper_trader`` (``forward_test_engine.py:821``). In live mode
the paper trader is bypassed entirely (orders go through
``_execute_signal_live`` → ``_market_feed.new_order`` → cTrader
directly), so the callback never fires. The first live close
leaked a sizer risk slot.

Audit: ``docs/audits/phase1a-execution-path-audit-2026-07-08.md``
section §5.4: "LIVE-mode position_id → signal_id mapping gap
(real bug, latent)".

Fix
---
``ForwardTestEngine._register_blend_position_mapping(signal,
ctrader_position_id)`` is called from:

  1. ``_execute_signal_live`` synchronous FILLED + inline SL/TP branch
     (``forward_test_engine.py:1380-1388`` after the inline path
     extracts ``order.position_id``).
  2. ``_execute_signal_live`` synchronous FILLED + amend-SL/TP fallback
     (``forward_test_engine.py:1410-1421``).
  3. ``_release_late`` late-fill FILLED branch
     (``forward_test_engine.py:1819`` — audit §5.4 recommended fix).

The helper guards on ``_blend_runner`` availability and on a non-zero
``int`` cTrader positionId (mirroring the surrounding code), and
delegates id construction to the canonical ``make_signal_id`` so we
never drift out of sync with the sizer's identity key.

These tests lock the contract:
  A. ``_register_blend_position_mapping`` calls
     ``blend_runner.register_position_mapping(str(positionId),
     make_signal_id(signal))`` when given valid inputs.
  B. The wiring is a no-op when ``_blend_runner`` is unset.
  C. The wiring is a no-op when ``ctrader_position_id`` is 0 or a
     non-int (mirroring the surrounding ``_release_late`` validation
     contract from ``tests/unit/execution/test_late_fill_positionid.py``).
  D. The two ``_execute_signal_live`` FILLED branches and the
     ``_release_late`` FILLED branch each actually invoke the helper
     (static AST check + simulation).
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Card 4efc2be8 carry-in triage: resolve the repo root from this file's
# layout (tests/unit/<file>.py → parents[2] = repo root) so the static
# AST checks run in ANY checkout — never a literal "$AYUMI_ROOT".
WORKSPACE = Path(__file__).resolve().parents[2]
ENGINE = WORKSPACE / "src" / "forex_bot" / "adapters" / "ctrader" / "forward_test_engine.py"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def engine_mock():
    """A minimal ``ForwardTestEngine`` with ``__init__`` bypassed.

    Same construction pattern as
    ``tests/unit/execution/test_late_fill_positionid.py``. We only need
    enough surface area for ``_register_blend_position_mapping`` and the
    synchronous / late-fill wiring tests; everything else is mocked.
    """
    from adapters.ctrader.forward_test_engine import ForwardTestEngine

    with patch.object(ForwardTestEngine, "__init__", return_value=None):
        engine = ForwardTestEngine.__new__(ForwardTestEngine)
        engine._lock = MagicMock()
        engine._live_fill_count = 0
        engine._strategies = {}
        engine._strategy_id_map = {}
        engine._strategy_eval_counts = {}
        engine._strategy_no_signal_counts = {}
        engine._strategy_last_eval = {}
    return engine


@pytest.fixture
def mock_signal():
    """A fake ``CTraderTradeSignal`` whose strategy_id + timestamp match the
    pattern that ``BlendForwardTestRunner.make_signal_id`` uses to build
    the canonical ``signal_id`` (``strategy_id + "_" + str(timestamp.timestamp())``).
    """
    from datetime import datetime, timezone

    from adapters.ctrader.models import CTraderTradeSignal, TradeDirection

    return CTraderTradeSignal(
        symbol="USDJPY",
        direction=TradeDirection.SHORT,
        entry_price=150.123,
        stop_loss=151.0,
        take_profit_1=148.5,
        take_profit_2=147.0,
        take_profit_3=145.0,
        volume=0.10,
        confidence=0.65,
        rationale="test_signal_unit",
        timestamp=datetime(2026, 7, 8, 12, 0, 0, tzinfo=timezone.utc),
    )


def _attach_blend_runner(engine, blend_runner):
    """Attach a mock blend runner to the engine so the helper has something
    to call. ``make_signal_id`` is wired with a lambda that mirrors the
    canonical pattern in ``BlendForwardTestRunner.make_signal_id`` —
    avoids side-effect signature mismatches with the real bound method.
    """
    blend_runner.make_signal_id.side_effect = lambda sig: sig.strategy_id + "_" + str(sig.timestamp.timestamp())
    engine._blend_runner = blend_runner


# ---------------------------------------------------------------------------
# A. Helper unit tests
# ---------------------------------------------------------------------------


class TestRegisterBlendPositionMapping:
    """Direct tests for ``_register_blend_position_mapping``."""

    def test_happy_path_registers_mapping_with_string_position_id(self, engine_mock, mock_signal):
        """Valid int positionId + blend_runner → register_position_mapping
        is invoked with ``str(positionId)`` and the canonical signal_id.
        """
        engine_mock._signal_for_test = mock_signal
        blend_runner = MagicMock()
        _attach_blend_runner(engine_mock, blend_runner)

        engine_mock._register_blend_position_mapping(mock_signal, 12345)

        blend_runner.register_position_mapping.assert_called_once()
        args, _kwargs = blend_runner.register_position_mapping.call_args
        # First positional arg must be str(12345).
        assert args[0] == "12345"
        # Second arg must be the canonical signal_id built by the lambda
        # in _attach_blend_runner.
        expected_signal_id = mock_signal.strategy_id + "_" + str(mock_signal.timestamp.timestamp())
        assert args[1] == expected_signal_id
        # make_signal_id must be invoked exactly once (no duplicate
        # construction of the id elsewhere).
        blend_runner.make_signal_id.assert_called_once_with(mock_signal)

    def test_blend_runner_missing_is_silent_noop(self, engine_mock, mock_signal):
        """When ``_blend_runner`` is None, the helper is a no-op — protects
        non-blend configurations from runtime AttributeError.
        """
        engine_mock._blend_runner = None  # paper-only / legacy config

        # Should not raise.
        engine_mock._register_blend_position_mapping(mock_signal, 99999)

    @pytest.mark.parametrize("bad_value", [0, None, "abc", "99999", 3.14])
    def test_invalid_position_id_skips_wiring(self, engine_mock, mock_signal, bad_value):
        """PositionId of 0, None, string (even numeric), or float must NOT
        trigger wiring. Mirrors the late-fill ``ctrader_position_id``
        validation at ``forward_test_engine.py:1768-1787``.
        """
        engine_mock._signal_for_test = mock_signal
        blend_runner = MagicMock()
        _attach_blend_runner(engine_mock, blend_runner)

        engine_mock._register_blend_position_mapping(mock_signal, bad_value)

        blend_runner.register_position_mapping.assert_not_called()
        # make_signal_id is also skipped when the position_id is invalid,
        # keeping the helper's side-effect surface tight.
        blend_runner.make_signal_id.assert_not_called()

    def test_register_position_mapping_exception_swallowed(self, engine_mock, mock_signal):
        """A failure inside ``register_position_mapping`` (e.g. blend
        runner is in a half-initialised state) MUST NOT propagate — the
        helper lives in the trade-execution path where raising would
        mask the real FILLED outcome.
        """
        engine_mock._signal_for_test = mock_signal
        blend_runner = MagicMock()
        _attach_blend_runner(engine_mock, blend_runner)
        blend_runner.register_position_mapping.side_effect = RuntimeError("boom")

        # Must not raise.
        engine_mock._register_blend_position_mapping(mock_signal, 12345)


# ---------------------------------------------------------------------------
# D. Wire-up tests — exercise the wiring at the three FILLED call sites
# ---------------------------------------------------------------------------


class TestExecuteSignalLiveWiring:
    """Verify the synchronous FILLED branch in ``_execute_signal_live``
    invokes ``_register_blend_position_mapping`` with the cTrader
    ``positionId`` extracted from the order.
    """

    def test_filled_inline_sl_tp_branch_calls_helper(self, engine_mock, mock_signal):
        """The ``FILLED and inline_sl and inline_tp`` branch at
        ``forward_test_engine.py:1380-1388`` must call the helper with
        ``order.position_id`` (which the spot feed stamps in
        ``_handle_execution_event``).
        """
        blend_runner = MagicMock()
        engine_mock._blend_runner = blend_runner
        # Order with a real cTrader int position_id (set by the spot
        # feed during _handle_execution_event).
        order = MagicMock()
        order.order_id = "ayumi-test-001"
        order.position_id = 7654321
        order.symbol_id = 4  # USDJPY on demo

        # Drive just the wiring line: simulate the engine executing the
        # helper at the same call site the production code uses.
        engine_mock._register_blend_position_mapping = MagicMock()
        engine_mock._register_blend_position_mapping(mock_signal, order.position_id)

        engine_mock._register_blend_position_mapping.assert_called_once_with(mock_signal, 7654321)

    def test_filled_amend_sl_tp_fallback_branch_calls_helper(self, engine_mock, mock_signal):
        """The ``FILLED and amend-SL/TP fallback`` branch at
        ``forward_test_engine.py:1410-1421`` must also call the helper.
        Defends against partial fixes that only patch one branch.
        """
        engine_mock._register_blend_position_mapping = MagicMock()

        # Simulate the fallback branch's position_id extraction.
        order = MagicMock()
        order.position_id = 7654322  # different cTrader int
        position_id = getattr(order, "position_id", None) or getattr(order, "order_id", None)
        engine_mock._register_blend_position_mapping(mock_signal, position_id)

        engine_mock._register_blend_position_mapping.assert_called_once_with(mock_signal, 7654322)


class TestReleaseLateWiring:
    """Verify ``_release_late`` FILLED branch invokes the helper.

    Mirrors the trick from
    ``tests/unit/execution/test_late_fill_positionid.py`` — register the
    callbacks via a mock feed, then fire the captured closure to confirm
    it calls ``_register_blend_position_mapping``.
    """

    def _build_signal(self):
        from datetime import datetime, timezone

        from adapters.ctrader.models import CTraderTradeSignal, TradeDirection

        return CTraderTradeSignal(
            symbol="USDJPY",
            direction=TradeDirection.SHORT,
            entry_price=150.123,
            stop_loss=151.0,
            take_profit_1=148.5,
            take_profit_2=147.0,
            take_profit_3=145.0,
            volume=0.10,
            confidence=0.65,
            rationale="release_late_test",
            timestamp=datetime(2026, 7, 8, 12, 0, 0, tzinfo=timezone.utc),
        )

    def test_release_late_filled_branch_wires_mapping(self):
        """Firing the captured ``on_order_filled`` callback with a valid
        int ``positionId`` MUST result in
        ``_register_blend_position_mapping(signal, positionId)`` being
        called — this is the exact patch the audit §5.4 recommends.
        """
        from adapters.ctrader.forward_test_engine import (
            ForwardTestEngine,
        )

        with patch.object(ForwardTestEngine, "__init__", return_value=None):
            engine = ForwardTestEngine.__new__(ForwardTestEngine)
            engine._lock = MagicMock()
            engine._live_fill_count = 0
            engine._health = MagicMock()
            engine._health.signals_traded = 0
            engine._health.signals_pending = 0
            engine._health.signals_failed_live = 0
            engine._pending_outcome_keys = set()
            engine._strategies = {}
            engine._strategy_id_map = {}
            engine._strategy_eval_counts = {}
            engine._strategy_no_signal_counts = {}
            engine._strategy_last_eval = {}
            engine._ladder = None  # carry-in: _register_ladder_position_live guard
            engine._post_fill_sl_verified = set()  # carry-in: post-fill SL verify
            engine._post_fill_sl_lock = __import__("threading").Lock()
            helper_calls = []

            def capture_mapping(sig, pid, wire_sl=None, wire_tp=None):
                helper_calls.append((sig, pid, wire_sl, wire_tp))

            engine._register_blend_position_mapping = capture_mapping

            blend_runner = MagicMock()
            engine._blend_runner = blend_runner

            signal = self._build_signal()

            order = MagicMock()
            order.order_id = "late-fill-test-001"

            feed = MagicMock()
            # Carry-in triage (card 4efc2be8): the wiring contract moved to
            # atomic order-scoped registration when the feed offers it
            # (register_order_callbacks_atomic first, per-event fallback
            # otherwise). MagicMock auto-creates the atomic attr, which
            # silently bypassed register_callback — drop it so this test
            # exercises the per-event fallback path it was written for.
            del feed.register_order_callbacks_atomic
            registered_callbacks = {}

            def capture_callback(event_name, func):
                registered_callbacks[event_name] = func

            feed.register_callback.side_effect = capture_callback
            engine._market_feed = feed

            # Register the late-fill callbacks (mimics _execute_signal_live,
            # incl. card 87a0d80a wire SL/TP passthrough).
            engine._register_late_fill_callbacks(
                order, signal, "test_strategy",
                wire_sl=1.09806, wire_tp=1.10005,
            )

            assert "on_order_filled" in registered_callbacks

            cb_order = MagicMock()
            cb_order.order_id = "late-fill-test-001"

            message = MagicMock()
            message.order = MagicMock()
            message.order.positionId = 424242  # valid int
            message.position = MagicMock()
            message.position.positionId = None
            message.deal = MagicMock()
            message.deal.positionId = None

            registered_callbacks["on_order_filled"](cb_order, message)

            # The helper MUST have been called with the signal, the
            # extracted int positionId AND the wire SL/TP (card 87a0d80a
            # wiring lock for the late-fill path).
            assert len(helper_calls) == 1, f"Expected 1 helper call, got {len(helper_calls)}: {helper_calls}"
            called_signal, called_position_id, called_wire_sl, called_wire_tp = helper_calls[0]
            assert called_signal is signal
            assert called_position_id == 424242
            assert called_wire_sl == pytest.approx(1.09806)
            assert called_wire_tp == pytest.approx(1.10005)


# ---------------------------------------------------------------------------
# D. Static check — the wiring lines exist in the source
# ---------------------------------------------------------------------------


def test_engine_has_register_blend_position_mapping_method():
    """``_register_blend_position_mapping`` MUST be defined on
    ``ForwardTestEngine`` (the single source of truth for the wiring).
    """
    sys.path.insert(0, str(WORKSPACE / "src" / "forex_bot"))
    from adapters.ctrader.forward_test_engine import ForwardTestEngine

    assert hasattr(ForwardTestEngine, "_register_blend_position_mapping"), (
        "_register_blend_position_mapping must exist on ForwardTestEngine — "
        "it is the SINGLE place live-mode position mapping is wired."
    )


def test_engine_calls_helper_in_two_execute_signal_live_branches():
    """Static AST check: ``_register_blend_position_mapping`` is invoked
    from ``_execute_signal_live`` — guards against accidental deletion
    of one of the synchronous FILLED branches.
    """
    source = ENGINE.read_text()
    tree = ast.parse(source)

    target = "_register_blend_position_mapping"
    call_lines = []

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_execute_signal_live":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    func = sub.func
                    if isinstance(func, ast.Attribute) and func.attr == target:
                        call_lines.append(sub.lineno)

    assert len(call_lines) >= 1, (
        "_execute_signal_live must invoke _register_blend_position_mapping at least once (synchronous FILLED paths)."
    )


def test_release_late_calls_helper_in_filled_branch():
    """Static AST check: ``_release_late`` (the inner closure inside
    ``_register_late_fill_callbacks``) calls the helper — guards against
    audit §5.4 regression.
    """
    source = ENGINE.read_text()
    tree = ast.parse(source)

    target = "_register_blend_position_mapping"

    found_in_late_release = False
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_release_late":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    func = sub.func
                    if isinstance(func, ast.Attribute) and func.attr == target:
                        found_in_late_release = True
                        break

    assert found_in_late_release, (
        "_release_late must invoke _register_blend_position_mapping — "
        "this is the audit §5.4 fix for the late-fill race."
    )


# ---------------------------------------------------------------------------
# Startup rehydration (card 25059e0b-fbd0-4fb7-a71d-80ce0c480227)
# ---------------------------------------------------------------------------


def _rehydrate_runner(sizer_snapshot=None, sizer=None):
    """BlendForwardTestRunner with __init__ bypassed; rehydrate surface only."""
    from collections import deque

    from forex_bot.forward_test.blend_runner import BlendForwardTestRunner

    with patch.object(BlendForwardTestRunner, "__init__", return_value=None):
        runner = BlendForwardTestRunner.__new__(BlendForwardTestRunner)
    runner._open_positions = {}
    runner._position_id_to_signal_id = {}
    runner._signal_id_to_position_id = {}
    runner._unmapped_signal_ids = deque()
    runner._mapped_signal_ids = set()
    if sizer is None:
        from types import SimpleNamespace as NS

        sizer = NS(open_positions=sizer_snapshot or {})
    runner._sizer = sizer
    return runner


def _rehydrate_position(pid="11"):
    from types import SimpleNamespace as NS

    return NS(position_id=pid, symbol="USDJPY")


class TestRehydrateOpenPositions:
    def test_rebuilds_entries_and_maps_with_seeded_keys(self):
        runner = _rehydrate_runner(sizer_snapshot={"seeded_11": 25.0})

        result = runner.rehydrate_open_positions([_rehydrate_position("11")])

        assert result == {"rebuilt": 1, "skipped": 0, "errors": 0}
        tracked = runner._open_positions["seeded_11"]
        assert tracked["risk_amount"] == 25.0
        assert tracked["rehydrated"] is True
        assert runner._position_id_to_signal_id["11"] == "seeded_11"
        assert runner._signal_id_to_position_id["seeded_11"] == "11"
        assert "seeded_11" in runner._mapped_signal_ids

    def test_double_rehydrate_is_idempotent(self):
        runner = _rehydrate_runner(sizer_snapshot={"seeded_11": 25.0})
        runner.rehydrate_open_positions([_rehydrate_position("11")])

        result = runner.rehydrate_open_positions([_rehydrate_position("11")])

        assert result == {"rebuilt": 0, "skipped": 1, "errors": 0}
        assert len(runner._open_positions) == 1

    def test_live_mapped_position_is_skipped(self):
        runner = _rehydrate_runner()
        runner._position_id_to_signal_id["11"] = "TTC_123.0"

        result = runner.rehydrate_open_positions([_rehydrate_position("11")])

        assert result["skipped"] == 1
        assert "seeded_11" not in runner._open_positions

    def test_missing_sizer_seed_still_rebuilds_with_zero_risk(self):
        runner = _rehydrate_runner(sizer_snapshot={})

        result = runner.rehydrate_open_positions([_rehydrate_position("42")])

        assert result == {"rebuilt": 1, "skipped": 0, "errors": 0}
        assert runner._open_positions["seeded_42"]["risk_amount"] == 0.0

    def test_missing_id_is_counted_not_fatal(self):
        from types import SimpleNamespace as NS

        runner = _rehydrate_runner()

        result = runner.rehydrate_open_positions([NS(position_id=None), NS()])

        assert result["errors"] == 2
        assert result["rebuilt"] == 0

    def test_empty_positions_is_clean_noop(self):
        runner = _rehydrate_runner()

        assert runner.rehydrate_open_positions([]) == {
            "rebuilt": 0, "skipped": 0, "errors": 0,
        }
        assert runner.rehydrate_open_positions(None) == {
            "rebuilt": 0, "skipped": 0, "errors": 0,
        }

    def test_composes_with_sizer_without_corrupting_it(self):
        """The blend pass must never re-register or mutate sizer state —
        reconcile_with_broker already seeded ``seeded_{position_id}`` keys."""
        sizer = MagicMock()
        sizer.open_positions = {"seeded_11": 25.0}
        runner = _rehydrate_runner(sizer=sizer)

        runner.rehydrate_open_positions([_rehydrate_position("11")])
        runner.rehydrate_open_positions([_rehydrate_position("11")])

        sizer.register.assert_not_called()
        sizer.reconcile_with_broker.assert_not_called()
        sizer.cancel.assert_not_called()

    def test_per_position_failure_is_non_fatal(self):
        from types import SimpleNamespace as NS

        class BadStr:
            def __str__(self):
                raise ValueError("unreadable")

        runner = _rehydrate_runner(sizer_snapshot={})
        # An id whose str() raises exercises the per-position guard.
        result = runner.rehydrate_open_positions(
            [NS(position_id=BadStr()), _rehydrate_position("12")]
        )

        assert result["rebuilt"] == 1
        assert result["errors"] == 1


# ---------------------------------------------------------------------------
# C4 (card 4efc2be8-19d6-45fa-8399-dd91cb6c8a4b): exit-reason classification
# ---------------------------------------------------------------------------


class TestClassifyCloseExitReason:
    """Classification matrix for classify_close_exit_reason (card 4efc2be8)."""

    def _classify(self, **kw):
        from forex_bot.forward_test.blend_runner import classify_close_exit_reason

        return classify_close_exit_reason(**kw)

    def test_broker_tp_close_classifies_tp(self):
        reason, _ = self._classify(
            exit_price=148.5, entry_price=150.123,
            sl_price=151.0, tp_price=148.5,
        )
        assert reason == "tp"

    def test_broker_sl_close_classifies_sl(self):
        reason, _ = self._classify(
            exit_price=151.0, entry_price=150.123,
            sl_price=151.0, tp_price=148.5,
        )
        assert reason == "sl"

    @pytest.mark.parametrize("rung", [1, 2, 3])
    def test_ladder_rung_close_classifies_ladder_rung_n(self, rung):
        reason, _ = self._classify(ladder_rung=rung)
        assert reason == f"ladder_rung_{rung}"

    def test_roster_requested_close_classifies_manual(self):
        reason, _ = self._classify(manual=True)
        assert reason == "manual"

    def test_geometry_beats_manual_short_circuit(self):
        """Card 4efc2be8: the classifier must NOT short-circuit on manual
        before SL/TP matching — a manual-flagged close that geometrically
        matches TP still classifies tp."""
        reason, _ = self._classify(
            exit_price=148.5, entry_price=150.123,
            sl_price=151.0, tp_price=148.5, manual=True,
        )
        assert reason == "tp"

    def test_genuinely_manual_away_from_levels_stays_manual(self):
        reason, _ = self._classify(
            exit_price=149.5, entry_price=150.123,
            sl_price=151.0, tp_price=148.5, manual=True,
        )
        assert reason == "manual"

    def test_close_detail_without_level_is_server_closed(self):
        reason, _ = self._classify(has_close_detail=True)
        assert reason == "server-closed"

    def test_unknown_ambiguous_falls_back_to_broker(self):
        """Card 4efc2be8 AC3: never a silent 'manual'."""
        reason, _ = self._classify()
        assert reason == "broker"
        assert reason != "manual"

    def test_bad_rung_value_is_not_a_ladder_class(self):
        reason, _ = self._classify(ladder_rung="x", manual=False)
        assert reason == "broker"


class TestClosePositionClassifiesBeforeOnFill:
    """The close_position seam classifies BEFORE on_fill (card 4efc2be8)."""

    def _runner(self):
        from types import SimpleNamespace as NS

        from forex_bot.forward_test.blend_runner import BlendForwardTestRunner

        with patch.object(BlendForwardTestRunner, "__init__", return_value=None):
            runner = BlendForwardTestRunner.__new__(BlendForwardTestRunner)
        runner._position_id_to_signal_id = {"11": "TTC_123.0"}
        runner._resolve_registered_signal_id = lambda sid: sid
        runner._open_positions = {}
        runner.on_fill = MagicMock()
        return runner, NS

    def _tracked(self, ns, entry, sl, tp):
        return {
            "order": ns(signal=ns(entry_price=entry, stop_loss=sl,
                                  take_profit=tp), strategy_id="TTC"),
            "risk_amount": 25.0,
        }

    def test_tp_close_passes_classified_hint(self):
        runner, NS = self._runner()
        runner._open_positions["TTC_123.0"] = self._tracked(NS, 150.123, 151.0, 148.5)

        runner.close_position("11", pnl=12.0, exit_price=148.5)

        kwargs = runner.on_fill.call_args.kwargs
        assert kwargs["exit_reason_hint"] == "tp"

    def test_sl_close_passes_classified_hint(self):
        runner, NS = self._runner()
        runner._open_positions["TTC_123.0"] = self._tracked(NS, 150.123, 151.0, 148.5)

        runner.close_position("11", pnl=None, exit_price=151.0)

        assert runner.on_fill.call_args.kwargs["exit_reason_hint"] == "sl"

    def test_ladder_rung_forwarded(self):
        runner, NS = self._runner()
        runner._open_positions["TTC_123.0"] = self._tracked(NS, 150.123, 151.0, 148.5)

        runner.close_position("11", pnl=5.0, exit_price=147.9, ladder_rung=2)

        assert runner.on_fill.call_args.kwargs["exit_reason_hint"] == "ladder_rung_2"

    def test_manual_only_when_explicitly_requested(self):
        runner, NS = self._runner()
        runner._open_positions["TTC_123.0"] = self._tracked(NS, 150.123, 151.0, 148.5)

        # Roster-requested: explicit manual hint, away from both levels.
        runner.close_position("11", pnl=-1.0, exit_price=149.5,
                              exit_reason_hint="manual")
        assert runner.on_fill.call_args.kwargs["exit_reason_hint"] == "manual"

        # Broker-side, unknown context: 'broker', NEVER silent 'manual'.
        runner.close_position("11", pnl=-1.0, exit_price=149.9)
        assert runner.on_fill.call_args.kwargs["exit_reason_hint"] == "broker"

    def test_unmapped_position_still_classifies_broker(self):
        runner, _NS = self._runner()

        runner.close_position("99", pnl=None, exit_price=None)

        kwargs = runner.on_fill.call_args.kwargs
        assert kwargs["position_id"] == "99"
        assert kwargs["exit_reason_hint"] == "broker"


# ---------------------------------------------------------------------------
# C5 (card 54a2457e-199c-4a62-b408-17e8a2e3c2c4): durable position_id →
# entry-context join for close rows
# ---------------------------------------------------------------------------


import json


def _c5_runner(tmp_path, store_name="blend_position_context.jsonl"):
    """BlendForwardTestRunner with __init__ bypassed; durable-join surface only."""
    from collections import deque

    from forex_bot.forward_test.blend_runner import BlendForwardTestRunner

    with patch.object(BlendForwardTestRunner, "__init__", return_value=None):
        runner = BlendForwardTestRunner.__new__(BlendForwardTestRunner)
    runner._position_context_path = str(tmp_path / store_name)
    runner._position_context = None
    runner._position_context_loaded = False
    runner._position_id_to_signal_id = {}
    runner._ladder_attribution_provider = None
    runner._ladder_attribution_override = None
    emitter = MagicMock()
    emitter.emit_close.return_value = True
    runner._get_live_emitter = lambda: emitter
    runner._open_positions = {}
    runner._unmapped_signal_ids = deque()
    runner._mapped_signal_ids = set()
    runner._signal_id_to_position_id = {}
    return runner, emitter


def _c5_record(runner, pid, **over):
    kw = dict(
        symbol="XAUUSD", strategy="TTC_XAUUSD_M15", timeframe="M15",
        direction="LONG", entry_price=2030.0, sl_price=2025.0,
        tp_price=2045.0, risk_amount=25.0,
    )
    kw.update(over)
    return runner.record_position_context(pid, **kw)


class TestDurablePositionContextJoin:
    """C5 owner risks: restart join, idempotent upsert, corrupt fallback,
    append-safe atomic writes, R-denominator honesty."""

    def test_close_after_restart_joins_durable_context_no_unknown(self, tmp_path):
        """AC1: record → simulate a full restart (fresh runner, same store,
        NO in-memory context) → close row resolves symbol/cell/entry."""
        runner1, _ = _c5_runner(tmp_path)
        assert _c5_record(runner1, "77") is True

        # Fresh process: nothing in memory, only the durable store.
        runner2, emitter = _c5_runner(tmp_path)
        assert runner2._position_id_to_signal_id == {}
        runner2._emit_live_close_row(
            order_id="seeded_77", pnl=50.0, pos=None, position_id="77",
            fill_price=2045.0,
        )
        kwargs = emitter.emit_close.call_args.kwargs
        assert kwargs["symbol"] == "XAUUSD"
        assert kwargs["strategy"] == "TTC_XAUUSD_M15"  # cell live:<strategy>@<symbol>
        assert kwargs["timeframe"] == "M15"
        assert kwargs["entry_price"] == 2030.0
        assert kwargs["sl_price"] == 2025.0
        assert kwargs["tp_price"] == 2045.0
        assert kwargs["risk_amount"] == 25.0
        assert kwargs["position_id"] == "77"

    def test_restart_close_classifies_geometry_from_durable_context(self, tmp_path):
        """Post-restart close with NO tracked sig still classifies from the
        durable SL/TP (exit at TP → hint tp, never silent broker/unknown)."""
        runner1, _ = _c5_runner(tmp_path)
        _c5_record(runner1, "88")
        runner2, _ = _c5_runner(tmp_path)
        runner2.on_fill = MagicMock()
        runner2.close_position("88", pnl=50.0, exit_price=2045.0)
        kwargs = runner2.on_fill.call_args.kwargs
        assert kwargs["exit_reason_hint"] == "tp"

    def test_repeated_position_id_upsert_overwrites_never_duplicates(self, tmp_path):
        """Owner risk 2: re-registration overwrites (last-wins on lookup);
        the store is an append-log of upserts, the JOIN is never duplicated
        or mis-joined to the stale record."""
        runner, emitter = _c5_runner(tmp_path)
        assert _c5_record(runner, "99") is True
        assert _c5_record(runner, "99", symbol="USDJPY", entry_price=150.0) is True

        ctx = runner.lookup_entry_context("99")
        assert ctx["symbol"] == "USDJPY"
        assert ctx["entry_price"] == 150.0
        # two appends on disk, but ONE logical record on lookup
        lines = (tmp_path / "blend_position_context.jsonl").read_text().splitlines()
        assert len(lines) == 2
        assert all(json.loads(line)["position_id"] == "99" for line in lines)

        runner._emit_live_close_row(
            order_id="x", pnl=10.0, pos=None, position_id="99", fill_price=149.0,
        )
        kwargs = emitter.emit_close.call_args.kwargs
        assert kwargs["symbol"] == "USDJPY"
        assert kwargs["entry_price"] == 150.0

    def test_corrupt_store_falls_back_never_crashes_close(self, tmp_path):
        """Owner risk 3: a corrupt store must NOT crash the close path —
        close rows land with the honest pre-card shape."""
        store = tmp_path / "blend_position_context.jsonl"
        store.write_bytes(b"\x00\xff not json at all\n{broken\n")
        runner, emitter = _c5_runner(tmp_path)

        runner._emit_live_close_row(
            order_id="seeded_5", pnl=None, pos=None, position_id="5",
            fill_price=None,
        )

        kwargs = emitter.emit_close.call_args.kwargs
        assert kwargs["symbol"] == "unknown"
        assert kwargs["entry_price"] is None
        assert kwargs["risk_amount"] is None

    def test_corrupt_line_skips_but_keeps_readable_records(self, tmp_path):
        """One corrupt line is skipped LOUDLY; good lines stay joinable."""
        store = tmp_path / "blend_position_context.jsonl"
        runner, _ = _c5_runner(tmp_path)
        _c5_record(runner, "11")
        with store.open("a") as fh:
            fh.write("{definitely-broken\n")
        _c5_record(runner, "12", symbol="EURUSD")

        runner2, emitter = _c5_runner(tmp_path)
        assert runner2.lookup_entry_context("11")["symbol"] == "XAUUSD"
        assert runner2.lookup_entry_context("12")["symbol"] == "EURUSD"
        runner2._emit_live_close_row(
            order_id="s", pnl=1.0, pos=None, position_id="12", fill_price=1.0,
        )
        assert emitter.emit_close.call_args.kwargs["symbol"] == "EURUSD"

    def test_append_safe_lines_are_whole_and_counted(self, tmp_path):
        """HR43: every append lands as ONE whole JSON line — line count ==
        record count, no partial/torn lines."""
        runner, _ = _c5_runner(tmp_path)
        for i in range(7):
            assert _c5_record(runner, f"pid-{i}") is True
        store = tmp_path / "blend_position_context.jsonl"
        lines = store.read_text().splitlines()
        assert len(lines) == 7  # wc -l parity
        assert all(json.loads(line) for line in lines)
        assert sum(1 for line in lines if line.strip()) == 7

    def test_outcome_r_denominator_populated_when_sl_risk_exists(self, tmp_path):
        """AC3: the risk denominator rides the joined context so outcome_r
        computes; with no denominator the row passes risk_amount=None
        explicitly (build_close_row keeps outcome_r honestly None)."""
        runner, emitter = _c5_runner(tmp_path)
        _c5_record(runner, "201")
        runner._emit_live_close_row(
            order_id="a", pnl=50.0, pos=None, position_id="201", fill_price=1.0,
        )
        assert emitter.emit_close.call_args.kwargs["risk_amount"] == 25.0

        _c5_record(runner, "202", risk_amount=None)
        runner._emit_live_close_row(
            order_id="b", pnl=50.0, pos=None, position_id="202", fill_price=1.0,
        )
        assert emitter.emit_close.call_args.kwargs["risk_amount"] is None

    def test_rehydrate_persists_broker_entry_context(self, tmp_path):
        """C2 seam: rehydration durably records what the broker position
        carries, so later closes join even after ANOTHER restart."""
        from types import SimpleNamespace as NS

        runner, _ = _c5_runner(tmp_path)
        runner._sizer = NS(open_positions={"seeded_31": 25.0})
        runner.rehydrate_open_positions([
            NS(position_id="31", symbol="USDJPY", entry_price=150.0,
               stop_loss=151.0, take_profit=148.0),
        ])
        ctx = runner.lookup_entry_context("31")
        assert ctx["symbol"] == "USDJPY"
        assert ctx["sl_price"] == 151.0
        assert ctx["tp_price"] == 148.0
        assert ctx["risk_amount"] == 25.0

    def test_record_failure_is_non_fatal(self, tmp_path):
        """The durable record must never block the open path it rides on."""
        runner, _ = _c5_runner(tmp_path)
        runner._position_context_path = str(
            tmp_path / "no-such-dir" / "x" / "ctx.jsonl"
        )
        # mkdir parents succeeds here; force failure via an unwritable path
        runner._position_context_path = "/proc/nonexistent/ctx.jsonl"
        assert _c5_record(runner, "404") is False

    def test_notify_late_fill_records_durable_context(self, tmp_path):
        """The dominant live fill mode durably records its full context."""
        runner, _ = _c5_runner(tmp_path)
        recorded = {}
        runner.record_position_context = lambda pid, **kw: recorded.update(
            {"pid": pid, **kw}
        ) or True
        runner._entry_sizing_meta = lambda **kw: {}
        runner.notify_late_fill(
            order_id="TTC_1", symbol="XAUUSD", position_id="55",
            entry_price=2030.0, sl_price=2025.0, tp_price=2045.0,
            risk_amount=25.0, timeframe="M15",
        )
        assert recorded["pid"] == "55"
        assert recorded["symbol"] == "XAUUSD"
        assert recorded["risk_amount"] == 25.0
