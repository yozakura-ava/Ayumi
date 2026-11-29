"""Tests for MarketState session resolution in runtime code.

Verifies that MarketState constructed via StrategyExecutor.try_evaluate()
gets current_session resolved from determine_session() instead of defaulting
to SessionType.OUTSIDE.
"""

import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

# Ensure src is on path
sys.path.insert(0, "src/forex_bot")

try:  # backtest.engine transitively imports pandas (optional on host lanes)
    from backtest.engine import Bar
    from backtest.types import SessionType, determine_session
except ModuleNotFoundError:  # pragma: no cover - host lane without pandas
    Bar = None  # type: ignore[assignment]
    SessionType = None  # type: ignore[assignment]

    def determine_session(*_a, **_k):  # type: ignore[misc]
        raise ModuleNotFoundError("pandas not available on this lane")


requires_pandas = pytest.mark.skipif(
    Bar is None, reason="pandas (transitive via backtest.engine) unavailable"
)


@requires_pandas
class TestDetermineSession:
    """Test the determine_session function directly."""

    def test_london_session(self):
        """10:00 UTC falls in London session (08-12 UTC range in backtest types)."""
        dt = datetime(2026, 7, 2, 10, 0, tzinfo=timezone.utc)
        result = determine_session(dt)
        assert result == SessionType.LONDON

    def test_ny_session(self):
        """17:00 UTC falls in NY_PM session (16-20 UTC range)."""
        dt = datetime(2026, 7, 2, 17, 0, tzinfo=timezone.utc)
        result = determine_session(dt)
        assert result == SessionType.NY_PM

    def test_ny_am_session(self):
        """13:00 UTC falls in NY_AM session (12-16 UTC range)."""
        dt = datetime(2026, 7, 2, 13, 0, tzinfo=timezone.utc)
        result = determine_session(dt)
        assert result == SessionType.NY_AM

    def test_asian_session(self):
        """03:00 UTC falls in Asian session (00-06 UTC range)."""
        dt = datetime(2026, 7, 2, 3, 0, tzinfo=timezone.utc)
        result = determine_session(dt)
        assert result == SessionType.ASIAN

    def test_outside_session(self):
        """06:00 UTC is outside all sessions."""
        dt = datetime(2026, 7, 2, 6, 0, tzinfo=timezone.utc)
        result = determine_session(dt)
        assert result == SessionType.OUTSIDE


@requires_pandas
class TestStrategyExecutorSessionResolution:
    """Test that StrategyExecutor.try_evaluate() resolves current_session."""

    def _make_bar(self, hour: int, close: float = 1.1000) -> Bar:
        return Bar(
            time=datetime(2026, 7, 2, hour, 0, tzinfo=timezone.utc),
            open=close,
            high=close + 0.0005,
            low=close - 0.0005,
            close=close,
            volume=1000,
        )

    def test_session_resolved_london(self):
        """When the latest bar is in London hours, current_session should be LONDON."""
        from engine.strategy_executor import StrategyExecutor

        # Build a minimal executor with enough bars (latest bar at 11:00 = London)
        bars = [self._make_bar(h) for h in range(7, 12)]

        slot = MagicMock()
        slot.id = "test-london"
        slot.symbol = "GBPUSD"
        slot.timeframe = "M15"

        strategy = MagicMock()
        strategy.evaluate = MagicMock(return_value=None)

        executor = StrategyExecutor(slot=slot, strategy=strategy, min_bars=1)
        executor._bars = bars
        executor._current_bar = None
        executor._bar_closed = True

        # Call try_evaluate; strategy returns None so no signal, but
        # the state should still be constructed with the right session.
        captured_state = []

        def capture(state):
            captured_state.append(state)
            return None

        strategy.evaluate = capture
        executor.try_evaluate()

        assert len(captured_state) == 1
        assert captured_state[0].current_session == SessionType.LONDON

    def test_session_resolved_ny(self):
        """When the latest bar is in NY hours, current_session should be NY."""
        from engine.strategy_executor import StrategyExecutor

        bars = [self._make_bar(h) for h in range(13, 18)]

        slot = MagicMock()
        slot.id = "test-ny"
        slot.symbol = "EURUSD"
        slot.timeframe = "M15"

        strategy = MagicMock()

        executor = StrategyExecutor(slot=slot, strategy=strategy, min_bars=1)
        executor._bars = bars
        executor._current_bar = None
        executor._bar_closed = True

        captured_state = []

        def capture(state):
            captured_state.append(state)
            return None

        strategy.evaluate = capture
        executor.try_evaluate()

        assert len(captured_state) == 1
        assert captured_state[0].current_session == SessionType.NY_PM

    def test_session_not_outside_during_active_hours(self):
        """During active session hours, current_session must not be OUTSIDE."""
        from engine.strategy_executor import StrategyExecutor

        bars = [self._make_bar(h) for h in range(9, 14)]

        slot = MagicMock()
        slot.id = "test-not-outside"
        slot.symbol = "GBPUSD"
        slot.timeframe = "M15"

        strategy = MagicMock()

        executor = StrategyExecutor(slot=slot, strategy=strategy, min_bars=1)
        executor._bars = bars
        executor._current_bar = None
        executor._bar_closed = True

        captured_state = []

        def capture(state):
            captured_state.append(state)
            return None

        strategy.evaluate = capture
        executor.try_evaluate()

        assert len(captured_state) == 1
        assert captured_state[0].current_session != SessionType.OUTSIDE


class TestGetTradingSessionUnchanged:
    """Regression: forex_bot.config.sessions.get_trading_session keeps its
    behaviour and the module must import WITHOUT pandas installed (the
    annotation is quoted + TYPE_CHECKING-guarded). No pandas import here.
    """

    def _get_fn(self):
        import sys

        if "src/forex_bot" not in sys.path:
            sys.path.insert(0, "src/forex_bot")
        from config.sessions import get_trading_session

        return get_trading_session

    def test_module_imports_without_pandas(self):
        import importlib
        import sys

        # Prove config.sessions does not REQUIRE pandas: import it with
        # pandas absent from sys.modules and with the import machinery
        # unable to find it (simulates the pandas-free host lane even on
        # lanes where pandas happens to be installed).
        saved = {k: v for k, v in sys.modules.items() if k == "pandas" or k.startswith("pandas.")}
        for k in list(saved):
            sys.modules.pop(k, None)
        import builtins

        real_import = builtins.__import__

        def _deny(name, *a, **k):
            if name == "pandas" or name.startswith("pandas."):
                raise ModuleNotFoundError("No module named 'pandas'")
            return real_import(name, *a, **k)

        try:
            builtins.__import__ = _deny
            importlib.reload(importlib.import_module("config.sessions"))
        finally:
            builtins.__import__ = real_import
            sys.modules.update(saved)
        self._get_fn()

    def test_aware_timestamp_tz_convert_utc(self):
        # pd.Timestamp is required for the aware path (.tz_convert); pandas
        # is imported LOCALLY (never at module scope) and skipped on lanes
        # where the optional dependency is absent (covered in docker lane).
        pd = pytest.importorskip("pandas")
        from datetime import timedelta

        get_trading_session = self._get_fn()
        # 15:00 UTC+2 == 13:00 UTC -> NY_OVERLAP; exercises tz_convert("UTC")
        ts = pd.Timestamp(
            datetime(2026, 7, 2, 15, 0, tzinfo=timezone(timedelta(hours=2)))
        )
        assert get_trading_session(ts).name == "NY_OVERLAP"

    def test_naive_timestamp_assumed_utc(self):
        get_trading_session = self._get_fn()
        # naive treated as UTC: 10:00 -> LONDON (07-12 window)
        assert get_trading_session(datetime(2026, 7, 2, 10, 0)).name == "LONDON"

    def test_session_windows_and_boundary(self):
        get_trading_session = self._get_fn()
        assert get_trading_session(datetime(2026, 7, 2, 3, 0)).name == "ASIAN"
        assert get_trading_session(datetime(2026, 7, 2, 13, 0)).name == "NY_OVERLAP"
        assert get_trading_session(datetime(2026, 7, 2, 18, 0)).name == "NY_AFTERNOON"
        assert get_trading_session(datetime(2026, 7, 2, 22, 0)).name == "OFF_HOURS"
        # 23:59 -> 00:00 boundary falls back to ASIAN (OFF_HOURS ends 23:59)
        assert get_trading_session(datetime(2026, 7, 2, 23, 59)).name == "ASIAN"


# ---------------------------------------------------------------------------
# MEDIUM-1 regression tests (card 8562abde): _patch_optional_target must
# re-raise ModuleNotFoundError for any module NOT in the optional allowlist,
# and tolerate only allowlisted (known-optional) missing modules.
# ---------------------------------------------------------------------------
from tests.conftest import _patch_optional_target


class TestPatchOptionalTargetAllowlist:
    def test_non_allowlisted_module_reraised(self, monkeypatch):
        # A genuinely missing adapter module must fail loudly, not no-op.
        monkeypatch.setattr(
            sys, "modules", {**sys.modules, "adapters.ctrader.paper_trader": None}
        )
        # Full-suite ordering: earlier ctrader tests may have imported the
        # real module, leaving it reachable as an attribute of the parent
        # package. pytest's string-target resolve() is getattr-first, so that
        # attribute bypasses the poisoned sys.modules entry and the patch
        # silently succeeds on the real module — no raise (CI red 2026-11-13,
        # runs 3-7). Clear the parent attribute too, so resolution must fall
        # back to the import machinery and hit the poisoned entry (AC1, card
        # cdbc2419). No-op when the parent package was never imported.
        parent = sys.modules.get("adapters.ctrader")
        if parent is not None:
            monkeypatch.delattr(parent, "paper_trader", raising=False)
        # The failure escapes (direct ModuleNotFoundError, or an ImportError
        # wrapping one as __cause__); either way it is NOT swallowed.
        with pytest.raises((ModuleNotFoundError, ImportError)) as excinfo:
            _patch_optional_target(
                monkeypatch,
                "adapters.ctrader.paper_trader.PaperTrader.__init__.__defaults__",
                (1,),
            )
        exc = excinfo.value.__cause__ or excinfo.value
        assert isinstance(exc, ModuleNotFoundError)
        assert exc.name.rsplit(".", 1)[-1] == "paper_trader"

    def test_allowlisted_module_tolerated(self, monkeypatch):
        # pandas is in the allowlist; a missing-module shape for it is
        # tolerated (returns False, no patch applied, no raise).
        monkeypatch.setattr(sys, "modules", {**sys.modules, "pandas": None})
        assert (
            _patch_optional_target(monkeypatch, "pandas.DataFrame", object())
            is False
        )
