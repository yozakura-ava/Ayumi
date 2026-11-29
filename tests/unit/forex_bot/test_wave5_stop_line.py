"""Scoped tests (card eec90a23 AC2): wave-5 demo runner stop-line payload.

HR5-scoped: exercises only ``_stop_summary_line`` formatting against stub
engines — no engine startup, no broker, no live paths.

Contract: the stop-line reports actual tracked fills/PnL when the paper
trader has stats, or an explicit not-tracked marker when it does not.
A fabricated zeros row (balance/trades/pnl with no stats) is forbidden.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

_SPEC = importlib.util.spec_from_file_location(
    "run_wave5_paper_demo", REPO / "src" / "forex_bot" / "run_wave5_paper_demo.py"
)
runner = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(runner)


class _Stats:
    def __init__(self, balance, trades, starting=10_000.0):
        self.current_balance = balance
        self.trades_executed = trades
        self.starting_balance = starting


class _Trader:
    def __init__(self, stats):
        self._stats = stats

    def get_stats(self):
        return self._stats


class _Engine:
    def __init__(self, trader=None):
        self._paper_trader = trader


PREFIX = "Forward test stopped:"


def test_tracked_stats_report_real_values():
    line = runner._stop_summary_line(_Engine(_Trader(_Stats(9_850.50, 3))))
    assert line.startswith(PREFIX)
    assert "balance=9850.50" in line
    assert "trades=3" in line
    assert "pnl=-149.50" in line


def test_tracked_zero_trades_is_honest_tracked_state():
    """Zero trades actually tracked by the paper trader is real data, not a
    fabricated row — still carries the tracked balance/pnl fields."""
    line = runner._stop_summary_line(_Engine(_Trader(_Stats(10_000.0, 0))))
    assert line.startswith(PREFIX)
    assert "trades=0" in line and "pnl=0.00" in line and "balance=10000.00" in line


def test_no_paper_trader_reports_not_tracked():
    line = runner._stop_summary_line(_Engine(None))
    assert line.startswith(PREFIX)
    assert "not tracked" in line
    # forbidden: a zeros row presented as ground truth
    assert "balance=" not in line and "pnl=" not in line and "trades=" not in line


def test_missing_paper_trader_attr_reports_not_tracked():
    class _Bare:
        pass

    line = runner._stop_summary_line(_Bare())
    assert "not tracked" in line
    assert "balance=" not in line


def test_stats_exception_degrades_to_not_tracked():
    class _BadTrader:
        def get_stats(self):
            raise RuntimeError("boom")

    line = runner._stop_summary_line(_Engine(_BadTrader()))
    assert "not tracked" in line
    assert "balance=" not in line


def test_get_stats_none_degrades_to_not_tracked():
    class _NoneTrader:
        def get_stats(self):
            return None

    line = runner._stop_summary_line(_Engine(_NoneTrader()))
    assert "not tracked" in line
    assert "balance=" not in line


def test_prefix_preserved_for_log_scrapers():
    for eng in (_Engine(None), _Engine(_Trader(_Stats(9_900.0, 1)))):
        assert runner._stop_summary_line(eng).startswith(PREFIX)
