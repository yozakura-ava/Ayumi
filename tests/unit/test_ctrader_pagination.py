"""Card 7db19604 regression tests — get_historical_bars multi-page fix.

All tests mock the network layer (no credentials, no sockets):
_run_reactor is replaced with asyncio.run and every client method that
touches cTrader is stubbed on the instance.

Covers the edge-case checklist:
  - full requested window returned (multi-page), deduped, chronological
  - no false "10000 bar limit" for sub-10k windows
  - request anchored on the requested start..end window
  - single-page path unchanged (one request, identical rows)
  - empty page terminates the loop; partial data still returned + gap warned
  - deliberate page-boundary overlap dedups exactly once
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from inspect import iscoroutinefunction
from unittest.mock import patch

import data.ctrader_client as cc
import pytest
from data.ctrader_client import CTraderHistoricalClient

M15_MS = 15 * 60 * 1000


@pytest.fixture
def client():
    return CTraderHistoricalClient(
        client_id="test_client_id",
        client_secret="test_secret",  # noqa: S106 - test fixture, not a real secret
        access_token="test_access_token",  # noqa: S105, S106 - test fixture, not a real secret
        refresh_token="test_refresh_token",  # noqa: S105, S106 - test fixture, not a real secret
        trader_login=12345,
    )


def _base_ms(day: str = "2026-01-01") -> int:
    dt = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _bars(ts_ms_list: list[int]) -> list[dict]:
    """Build minimal bar dicts (shape matches _a_fetch_trendbars output)."""
    return [
        {
            "utc_timestamp_ms": ts,
            "open": 1.0,
            "high": 1.1,
            "low": 0.9,
            "close": 1.05,
            "volume": 10,
        }
        for ts in ts_ms_list
    ]


def _window_ts(start_ms: int, n: int, step_ms: int = M15_MS) -> list[int]:
    return [start_ms + i * step_ms for i in range(n)]


def _install_server(client: CTraderHistoricalClient, pages: list[list[dict]]):
    """Serve the prepared pages in request order; record requested ranges."""
    calls: list[tuple[int, int]] = []

    async def fake_fetch(cl, symbol_id, period, from_ts, to_ts):
        calls.append((from_ts, to_ts))
        if not pages:
            return []
        return pages.pop(0)

    async def fake_noop(*a, **k):
        return None

    class _DummyClient:
        def startService(self):
            pass

        def stopService(self):
            pass

    client._new_client = lambda: _DummyClient()
    client._auth = fake_noop
    client._a_ensure_symbols = fake_noop
    client._resolve_symbol = lambda symbol: 1
    client._a_fetch_trendbars = fake_fetch
    return calls


def _fake_reactor(coro):
    inner = coro() if iscoroutinefunction(coro) else coro
    return asyncio.run(inner)


def _fetch(client, symbol="EURUSD", tf="M15", start="2026-01-01", end="2026-01-02"):
    with patch.object(cc, "_run_reactor", _fake_reactor):
        return client.get_historical_bars(symbol, tf, start, end)


class TestMultiPageFullWindow:
    def test_full_window_returned_chronological_deduped(self, client):
        # 2.5k-bar M15 window => 3 server pages at 1000 bars/page,
        # earliest-first per requested range.
        start_ms = _base_ms()
        total = 2500
        all_ts = _window_ts(start_ms, total)
        page_size = 1000

        async def ranged_fetch(cl, symbol_id, period, from_ts, to_ts):
            in_win = [t for t in all_ts if from_ts <= t <= to_ts]
            return _bars(in_win[:page_size])

        async def fake_noop(*a, **k):
            return None

        class _DummyClient:
            def startService(self):
                pass

            def stopService(self):
                pass

        client._new_client = lambda: _DummyClient()
        client._auth = fake_noop
        client._a_ensure_symbols = fake_noop
        client._resolve_symbol = lambda symbol: 1
        client._a_fetch_trendbars = ranged_fetch

        end_ms = start_ms + total * M15_MS + 86_400_000  # +1d margin covers window
        end_date = datetime.fromtimestamp(end_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        df = _fetch(client, start="2026-01-01", end=end_date)

        assert len(df) == total
        dates = df["Date"].tolist()
        assert dates == sorted(dates)
        assert len(set(dates)) == total

    def test_no_false_10k_limit_for_sub_10k_window(self, client, caplog):
        # The historical defect logged "Reached 10000 bar limit" on a
        # ~2.9k-bar window; the fixed accounting must not.
        start_ms = _base_ms()
        total = 2900
        all_ts = _window_ts(start_ms, total)

        async def ranged_fetch(cl, symbol_id, period, from_ts, to_ts):
            in_win = [t for t in all_ts if from_ts <= t <= to_ts]
            return _bars(in_win[:1000])

        async def fake_noop(*a, **k):
            return None

        class _DummyClient:
            def startService(self):
                pass

            def stopService(self):
                pass

        client._new_client = lambda: _DummyClient()
        client._auth = fake_noop
        client._a_ensure_symbols = fake_noop
        client._resolve_symbol = lambda symbol: 1
        client._a_fetch_trendbars = ranged_fetch

        end_date = datetime.fromtimestamp(
            (start_ms + total * M15_MS + 86_400_000) / 1000, tz=timezone.utc
        ).strftime("%Y-%m-%d")
        with caplog.at_level(logging.WARNING, logger="data.ctrader_client"):
            df = _fetch(client, start="2026-01-01", end=end_date)

        assert len(df) == total
        assert not any("limit" in r.message.lower() for r in caplog.records)

    def test_anchored_on_requested_start(self, client):
        # Window whose earliest data exists: earliest returned row must be
        # the requested start, not the most recent page tail.
        start_ms = _base_ms("2026-01-01")
        total = 2500
        all_ts = _window_ts(start_ms, total)

        async def ranged_fetch(cl, symbol_id, period, from_ts, to_ts):
            in_win = [t for t in all_ts if from_ts <= t <= to_ts]
            return _bars(in_win[:1000])

        async def fake_noop(*a, **k):
            return None

        class _DummyClient:
            def startService(self):
                pass

            def stopService(self):
                pass

        client._new_client = lambda: _DummyClient()
        client._auth = fake_noop
        client._a_ensure_symbols = fake_noop
        client._resolve_symbol = lambda symbol: 1
        client._a_fetch_trendbars = ranged_fetch

        end_date = datetime.fromtimestamp(
            (start_ms + total * M15_MS + 86_400_000) / 1000, tz=timezone.utc
        ).strftime("%Y-%m-%d")
        df = _fetch(client, start="2026-01-01", end=end_date)

        expected_first = datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc)
        assert df.iloc[0]["Date"] == expected_first.strftime("%Y-%m-%d %H:%M")


class TestSinglePageUnchanged:
    def test_single_page_one_request_identical_rows(self, client):
        start_ms = _base_ms()
        total = 500  # fits in one 1000-bar page
        page = _bars(_window_ts(start_ms, total))
        calls = _install_server(client, [list(page)])

        end_date = datetime.fromtimestamp(
            (start_ms + total * M15_MS + 86_400_000) / 1000, tz=timezone.utc
        ).strftime("%Y-%m-%d")
        df = _fetch(client, start="2026-01-01", end=end_date)

        assert len(calls) == 1
        assert len(df) == total
        assert df.iloc[0]["Date"] == datetime.fromtimestamp(
            start_ms / 1000, tz=timezone.utc
        ).strftime("%Y-%m-%d %H:%M")
        assert df.iloc[-1]["Date"] == datetime.fromtimestamp(
            page[-1]["utc_timestamp_ms"] / 1000, tz=timezone.utc
        ).strftime("%Y-%m-%d %H:%M")


class TestEmptyPageTermination:
    def test_empty_page_stops_loop_partial_returned_with_warning(self, client, caplog):
        start_ms = _base_ms()
        # Timeline has only 1000 bars; the requested window (Jan -> Feb)
        # spans multiple 1000-candle sub-windows, so sub-window 2+ hits
        # the empty page upstream and the loop must stop cleanly.
        timeline = _bars(_window_ts(start_ms, 1000))

        async def ranged_fetch(cl, symbol_id, period, from_ts, to_ts):
            in_win = [b for b in timeline if from_ts <= b["utc_timestamp_ms"] <= to_ts]
            return [dict(b) for b in in_win[:1000]]

        async def fake_noop(*a, **k):
            return None

        class _DummyClient:
            def startService(self):
                pass

            def stopService(self):
                pass

        client._new_client = lambda: _DummyClient()
        client._auth = fake_noop
        client._a_ensure_symbols = fake_noop
        client._resolve_symbol = lambda symbol: 1
        client._a_fetch_trendbars = ranged_fetch

        with caplog.at_level(logging.WARNING, logger="data.ctrader_client"):
            df = _fetch(client, start="2026-01-01", end="2026-02-01")

        # Test terminates (no hang), partial data preserved, gap reported.
        assert len(df) == 1000
        assert any("Incomplete window" in r.message for r in caplog.records)


class TestOverlapDedup:
    def test_overlapping_pages_dedup_exactly_once(self, client):
        # Deliberately overlapping server: pages advance by only 900 bars
        # per 1000-bar page => 100-bar overlap at each boundary.
        start_ms = _base_ms()
        total = 2700
        all_ts = _window_ts(start_ms, total)
        step = 900

        served: list[list[dict]] = []
        pos = 0
        while pos < total:
            served.append(_bars(all_ts[pos:pos + 1000]))
            pos += step
        _calls = _install_server(client, served)

        # End date chosen so the window contains all 2700 candles.
        end_date = datetime.fromtimestamp(
            (start_ms + total * M15_MS + 86_400_000) / 1000, tz=timezone.utc
        ).strftime("%Y-%m-%d")
        df = _fetch(client, start="2026-01-01", end=end_date)

        assert len(df) == total  # dedup removed every overlap
        dates = df["Date"].tolist()
        assert len(set(dates)) == total  # no duplicate index entries
        # Boundary rows survived exactly once (row at first overlap point).
        boundary_ts = all_ts[900]
        boundary_str = datetime.fromtimestamp(boundary_ts / 1000, tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M"
        )
        assert dates.count(boundary_str) == 1
