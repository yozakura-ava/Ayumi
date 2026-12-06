"""Unit tests for kill_switch_watchdog market-hours unification (card 3ba17325).

The watchdog must NOT carry its own forex weekend predicate: it imports the
shared NY-anchored module `adapters.ctrader.market_hours.is_forex_market_closed`
(owner ruling, Craig 2026-12-06: Sunday open 17:00 America/New_York, Friday
close 17:00 America/New_York, tz-aware DST, no Monday close).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from adapters.ctrader.market_hours import is_forex_market_closed as shared_predicate


def _write_heartbeat(filepath: str, age_seconds: float = 120) -> None:
    ts = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    Path(filepath).parent.mkdir(parents=True, exist_ok=True)
    Path(filepath).write_text(
        json.dumps({"last_beat": ts.isoformat(), "pid": 123, "engine_running": True})
    )


class TestNoPrivatePredicate:
    def test_watchdog_uses_shared_module_function(self):
        """The watchdog's predicate IS the shared module's function object."""
        import scripts.kill_switch_watchdog as w

        assert w.is_forex_market_closed is shared_predicate

    def test_no_private_weekend_predicate_or_constants(self, monkeypatch):
        """`_is_forex_market_closed` / `_WEEKEND_*` must not exist in the module."""
        import scripts.kill_switch_watchdog as w

        assert not hasattr(w, "_is_forex_market_closed")
        weekend_consts = [n for n in vars(w) if n.startswith("_WEEKEND")]
        assert weekend_consts == []


class TestWatchdogMarketClosedSkip:
    def _watchdog(self, tmp_path):
        from scripts.kill_switch_watchdog import KillSwitchWatchdog

        heartbeat = str(tmp_path / "heartbeat_trading.json")
        _write_heartbeat(heartbeat, age_seconds=300)  # very stale
        return KillSwitchWatchdog(
            heartbeat_file=heartbeat,
            check_interval=1,
            stale_threshold=30,
            state_dir=str(tmp_path / "ks"),
        )

    def test_stale_heartbeat_ignored_when_market_closed(self, tmp_path):
        wd = self._watchdog(tmp_path)
        with patch("scripts.kill_switch_watchdog.is_forex_market_closed", return_value=True):
            assert wd.check_once() is True
        # No kill activated: no history written
        history = Path(tmp_path / "ks") / "history.jsonl"
        assert not history.exists() or history.read_text().strip() == ""

    def test_stale_heartbeat_checked_when_market_open(self, tmp_path):
        wd = self._watchdog(tmp_path)
        with patch("scripts.kill_switch_watchdog.is_forex_market_closed", return_value=False):
            assert wd.check_once() is False

    def test_closed_skip_uses_real_ny_anchored_predicate(self, tmp_path):
        """Monday morning UTC is OPEN under the NY-anchored week — the watchdog
        must consult the shared module, not a Monday-close copy."""
        from scripts.kill_switch_watchdog import is_forex_market_closed

        monday_morning = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
        assert is_forex_market_closed(monday_morning) is False
        saturday = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        assert is_forex_market_closed(saturday) is True
