"""Targeted tests for card f96d9981 — backfill-only collector surface.

Scope (HR5): the f96d9981 delta only —
  * gap_ledger transitions on MarketDuckDbWriter (record/set status, backfill writes)
  * GapLedgerDrainer pickup semantics (Rin L3: supersede covered rows, never re-backfill)
  * partial-row recovery (r1 F-MED-1): depth-capped 'partial' rows re-enter the
    drain and reach terminal status; terminal rows never re-open/re-fetch
  * D6 calendar-day tolerance for crypto vs FX weekend seams (market_hours)
  * borrow wiring (run_gap_drain refuses to open a second cTrader session)
  * new-symbol history backfill with honest depth-cap reporting
  * daily double-check pass

Fully offline: DuckDB runs on tmp_path scratch files; the cTrader side is a
fake borrowed client (SimpleNamespace with fetch_trendbars). No live cTrader,
no live DB, no engine service.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from adapters.ctrader.collector import (
    DEFAULT_DOUBLE_CHECK_TIMEFRAMES,
    SECONDS_PER_DAY,
    GapLedgerDrainer,
    backfill_symbol_history,
    calendar_dates_in_window,
    is_crypto_symbol,
    missing_units,
    run_daily_double_check,
    run_gap_drain,
)
from adapters.ctrader.connection_manager import (
    ConnectionManager,
    SharedConnectionError,
)
from storage.market_duckdb_writer import GAP_TERMINAL_STATUSES, MarketDuckDbWriter

UTC = timezone.utc

# The REAL weekend seam of the sprint window (Fri 2026-11-13 → Sun 2026-11-15):
# engine persistence hole Fri 00:00Z–16:35Z + FX weekend close Fri 22:00Z.
FRI_0015 = int(datetime(2026, 11, 13, 0, 15, tzinfo=UTC).timestamp())
SUN_2145 = int(datetime(2026, 11, 15, 21, 45, tzinfo=UTC).timestamp())


def epoch(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp())


@pytest.fixture()
def writer(tmp_path):
    w = MarketDuckDbWriter(tmp_path / "scratch.duckdb", allow_stale=True)
    yield w
    w.close()


def make_bar(ts: int, price: float = 1.0):
    return {
        "ts": ts, "open": price, "high": price + 0.5,
        "low": price - 0.5, "close": price + 0.1, "volume": 3.0,
    }


def m15_slots(start_ts: int, end_ts: int, step: int = 900):
    out = []
    slot = start_ts if start_ts % step == 0 else start_ts + (step - start_ts % step)
    while slot <= end_ts:
        out.append(slot)
        slot += step
    return out


def fake_bars(slots, price: float = 1.0):
    """Bar list shaped like the borrowed feed's fetch_trendbars output."""
    return [
        SimpleNamespace(
            time=datetime.fromtimestamp(ts, tz=UTC),
            open=price, high=price + 0.5, low=price - 0.5,
            close=price + 0.1, volume=3,
        )
        for ts in slots
    ]


class FakeTrendbarClient:
    """Stands in for the BORROWED engine feed client.

    depth_periods: how many M15-equivalent periods of history the fake API
    can serve, ending at `now` — smaller than the requested lookback
    simulates the cTrader history depth cap.
    """

    def __init__(self, depth_periods: int, now_ts: int, period_seconds: int):
        self.depth_periods = depth_periods
        self.now_ts = now_ts
        self.period_seconds = period_seconds
        self.calls = []

    def fetch_trendbars(self, symbol, period_minutes, count):
        self.calls.append((symbol, period_minutes, count))
        step = period_minutes * 60
        assert step == self.period_seconds, "adapter must derive period from timeframe"
        n = min(int(count), self.depth_periods)
        return fake_bars(
            [self.now_ts - k * step for k in range(n)]
        )


# ── coverage semantics (D6 calendar-day vs FX weekend seam) ──────────────────


class TestCoverageUnits:
    def test_fx_weekend_seam_excluded(self):
        # Fri 00:15 → Sun 21:45 at M15: 87 Friday slots + 4 Sunday slots
        # (21:00/21:15/21:30/21:45); Saturday must contribute zero units.
        units = missing_units("EURUSD", "M15", FRI_0015, SUN_2145, set())
        assert len(units) == 91
        saturday = [
            u for u in units
            if datetime.fromtimestamp(u[0], tz=UTC).weekday() == 5
        ]
        assert saturday == []
        friday_last = epoch("2026-11-13T21:45:00")
        assert (friday_last, friday_last) in units
        sunday_first = epoch("2026-11-15T21:00:00")
        assert (sunday_first, sunday_first) in units

    def test_crypto_calendar_day_includes_saturday(self):
        # D6: a bar-less Saturday is a REAL crypto gap, not a seam.
        start = epoch("2026-11-13T00:00:00")
        end = epoch("2026-11-15T21:45:00")
        units = missing_units("BTCUSD", "M15", start, end, set())
        dates = [datetime.fromtimestamp(u[0], tz=UTC).date() for u in units]
        assert len(dates) == 3
        assert [d.isoformat() for d in dates] == [
            "2026-11-13", "2026-11-14", "2026-11-15",
        ]

    def test_crypto_day_with_any_bar_is_covered(self):
        start = epoch("2026-11-13T00:00:00")
        end = epoch("2026-11-15T21:45:00")
        existing = {
            epoch("2026-11-13T12:07:00"),
            epoch("2026-11-14T03:33:00"),
            epoch("2026-11-15T21:45:00"),
        }
        assert missing_units("BTCUSD", "H1", start, end, existing) == []

    def test_fx_slot_with_existing_bar_not_missing(self):
        existing = set(m15_slots(FRI_0015, epoch("2026-11-13T01:00:00")))
        units = missing_units("EURUSD", "M15", FRI_0015, epoch("2026-11-13T01:00:00"), existing)
        assert units == []

    def test_empty_window(self):
        assert missing_units("EURUSD", "M15", SUN_2145, FRI_0015, set()) == []

    def test_calendar_dates_boundaries(self):
        dates = calendar_dates_in_window(epoch("2026-11-13T23:00:00"), epoch("2026-11-15T00:00:00"))
        assert [d.isoformat() for d in dates] == ["2026-11-13", "2026-11-14", "2026-11-15"]
        assert calendar_dates_in_window(SUN_2145, FRI_0015) == []

    def test_is_crypto_symbol(self):
        assert is_crypto_symbol("btcusd")
        assert is_crypto_symbol("ETHUSD")
        assert not is_crypto_symbol("XAUUSD")


# ── writer-side gap ledger transitions ────────────────────────────────────────


class TestWriterGapLedger:
    def test_record_gap_new_and_dedupe(self, writer):
        assert writer.record_gap("EURUSD", "M15", FRI_0015, FRI_0015, "daily-double-check")
        assert not writer.record_gap("EURUSD", "M15", FRI_0015, FRI_0015, "daily-double-check")
        rows = writer.pending_gaps()
        assert len(rows) == 1
        assert rows[0]["reason"] == "daily-double-check"

    def test_set_gap_status_transition_and_lock(self, writer):
        writer.record_gap("EURUSD", "H1", FRI_0015, SUN_2145, "gap-detected")
        assert writer.set_gap_status("EURUSD", "H1", FRI_0015, SUN_2145, "resolved")
        # terminal rows are never re-opened; second transition is a no-op
        assert not writer.set_gap_status("EURUSD", "H1", FRI_0015, SUN_2145, "superseded")
        statuses = {r["status"] for r in writer.gap_rows(statuses=("resolved", "superseded", "pending", "partial"))}
        assert statuses == {"resolved"}
        with pytest.raises(ValueError):
            writer.set_gap_status("EURUSD", "H1", FRI_0015, SUN_2145, "bogus")

    def test_upsert_backfill_bars_source_idempotent_and_tip_forward(self, writer):
        slots = m15_slots(FRI_0015, FRI_0015 + 900 * 5)
        n = writer.upsert_backfill_bars("EURUSD", "M15", [make_bar(t) for t in slots])
        assert n == len(slots)
        # idempotent: same keys overwrite, no duplicates
        assert writer.upsert_backfill_bars("EURUSD", "M15", [make_bar(t) for t in slots]) == len(slots)
        rows = writer.bar_timestamps("EURUSD", "M15", FRI_0015, FRI_0015 + 900 * 5)
        assert rows == set(slots)
        # backfill extending beyond the live tip moves continuity forward:
        # next live bar at tip+step must NOT record a spurious gap
        tip = slots[-1]
        assert writer.upsert_live_bar(
            "EURUSD", "M15",
            datetime.fromtimestamp(tip + 900, tz=UTC),
            1.0, 1.5, 0.5, 1.2, 3.0,
        )
        assert writer.gap_rows(statuses=("pending",)) == []

    def test_bar_range_and_known_symbols(self, writer):
        assert writer.bar_range("BTCUSD", "M15") == (None, None)
        writer.upsert_backfill_bars("BTCUSD", "M15", [make_bar(t) for t in (100, 200, 300)])
        assert writer.bar_range("BTCUSD", "M15") == (100, 300)
        assert writer.known_symbols() == ["BTCUSD"]


# ── GapLedgerDrainer pickup semantics (Rin L3) ───────────────────────────────


class TestGapLedgerDrainer:
    def test_covered_row_superseded_without_fetch(self, writer):
        slots = m15_slots(FRI_0015, SUN_2145)
        writer.upsert_backfill_bars("EURUSD", "M15", [make_bar(t) for t in slots])
        writer.record_gap("EURUSD", "M15", FRI_0015, SUN_2145, "gap-detected")

        def forbidden_fetch(*_a):
            raise AssertionError("covered window must not be re-backfilled (Rin L3)")

        report = GapLedgerDrainer(writer, fetch_bars=forbidden_fetch).drain_pending()
        assert report["examined"] == 1
        assert report["superseded"] == 1
        assert writer.pending_gaps() == []

    def test_resolve_after_backfill(self, writer):
        writer.record_gap("EURUSD", "M15", FRI_0015, SUN_2145, "gap-detected")
        wanted = m15_slots(FRI_0015, SUN_2145)
        seen = {}

        def fetch(symbol, timeframe, start_ts, end_ts):
            seen["args"] = (symbol, timeframe, start_ts, end_ts)
            return [make_bar(t) for t in wanted]

        report = GapLedgerDrainer(writer, fetch_bars=fetch).drain_pending()
        assert report["resolved"] == 1
        assert seen["args"] == ("EURUSD", "M15", FRI_0015, SUN_2145)
        assert writer.bar_timestamps("EURUSD", "M15", FRI_0015, SUN_2145) == set(wanted)
        assert writer.pending_gaps() == []
        assert {r["status"] for r in writer.gap_rows(statuses=("resolved",))} == {"resolved"}

    def test_partial_when_fetch_hits_depth_cap(self, writer):
        writer.record_gap("EURUSD", "M15", FRI_0015, SUN_2145, "gap-detected")
        friday_only = m15_slots(FRI_0015, epoch("2026-11-13T21:45:00"))

        report = GapLedgerDrainer(
            writer,
            fetch_bars=lambda s, tf, a, b: [make_bar(t) for t in friday_only],
        ).drain_pending()
        # honest non-terminal state: 4 Sunday units still missing
        assert report["partial"] == 1
        leftovers = writer.gap_rows(statuses=("pending", "partial"))
        assert [r["status"] for r in leftovers] == ["partial"]
        assert writer.bar_timestamps("EURUSD", "M15", FRI_0015, SUN_2145) == set(friday_only)

    def test_no_fetch_keeps_row_pending(self, writer):
        writer.record_gap("EURUSD", "M15", FRI_0015, FRI_0015, "stale-replay-refused")
        report = GapLedgerDrainer(writer, fetch_bars=None).drain_pending()
        assert report["pending"] == 1
        assert [r["status"] for r in writer.pending_gaps()] == ["pending"]

    def test_fetch_error_keeps_row_pending(self, writer):
        writer.record_gap("EURUSD", "M15", FRI_0015, FRI_0015, "gap-detected")

        def boom(*_a):
            raise TimeoutError("trendbar timeout")

        report = GapLedgerDrainer(writer, fetch_bars=boom).drain_pending()
        assert report["pending"] == 1
        detail = report["rows"][0]["detail"]
        assert detail.startswith("fetch-error:TimeoutError")
        assert writer.pending_gaps()

    def test_crypto_resolves_on_calendar_day_coverage(self, writer):
        # D6: BTCUSD needs ONE bar per calendar day, not every M15 slot.
        start = epoch("2026-11-13T00:00:00")
        end = SUN_2145
        writer.record_gap("BTCUSD", "M15", start, end, "gap-detected")
        per_day = [
            epoch("2026-11-13T12:00:00"),
            epoch("2026-11-14T08:00:00"),  # Saturday — crypto trades it
            epoch("2026-11-15T21:00:00"),
        ]

        class SpyClient:
            def fetch_trendbars(self, symbol, period_minutes, count):
                return fake_bars(per_day)

        report = GapLedgerDrainer(
            writer, fetch_bars=trendbar_window_fetch_spy(SpyClient())
        ).drain_pending()
        assert report["resolved"] == 1
        assert writer.pending_gaps() == []

    def test_crypto_partial_when_a_calendar_day_is_missing(self, writer):
        start = epoch("2026-11-13T00:00:00")
        end = SUN_2145
        writer.record_gap("BTCUSD", "M15", start, end, "gap-detected")
        fri_sat_only = [epoch("2026-11-13T12:00:00"), epoch("2026-11-14T08:00:00")]
        report = GapLedgerDrainer(
            writer,
            fetch_bars=lambda s, tf, a, b: [make_bar(t) for t in fri_sat_only],
        ).drain_pending()
        assert report["partial"] == 1  # Sunday has no bars: still non-terminal

    def test_partial_row_recovers_superseded_on_late_coverage(self, writer):
        """r1 F-MED-1: a depth-capped 'partial' row must re-enter the drain
        and reach terminal (superseded) once late bars cover its window —
        without any further fetch; terminal rows never re-open.
        """
        writer.record_gap("EURUSD", "M15", FRI_0015, SUN_2145, "gap-detected")
        friday_only = m15_slots(FRI_0015, epoch("2026-11-13T21:45:00"))

        # pass 1: history depth cap → row lands 'partial' (4 Sunday units)
        report = GapLedgerDrainer(
            writer,
            fetch_bars=lambda s, tf, a, b: [make_bar(t) for t in friday_only],
        ).drain_pending()
        assert report["partial"] == 1
        assert [r["status"] for r in writer.gap_rows(statuses=("partial",))] == ["partial"]

        # late/live bars cover the remainder while the row sits 'partial'
        sunday_tail = m15_slots(epoch("2026-11-15T21:00:00"), SUN_2145)
        writer.upsert_backfill_bars("EURUSD", "M15", [make_bar(t) for t in sunday_tail])

        def forbidden_fetch(*_a):
            raise AssertionError("covered partial row must not be re-fetched")

        # pass 2: the PARTIAL row is picked up and superseded — never re-pulled
        report = GapLedgerDrainer(writer, fetch_bars=forbidden_fetch).drain_pending()
        assert report["examined"] == 1, "partial row must re-enter the drain"
        assert report["superseded"] == 1
        statuses = {r["status"] for r in writer.gap_rows(
            statuses=("pending", "partial", *GAP_TERMINAL_STATUSES))}
        assert statuses == {"superseded"}

        # pass 3: terminal rows are invisible to the drain
        report = GapLedgerDrainer(writer, fetch_bars=forbidden_fetch).drain_pending()
        assert report["examined"] == 0

    def test_partial_row_resolves_when_fetch_finally_covers(self, writer):
        """r1 F-MED-1 second branch: partial → a later pass completes the
        window → resolved; exactly two fetches (the partial's, then the
        re-entry's); terminal rows never re-fetched.
        """
        calls = []

        def fetch(symbol, timeframe, start_ts, end_ts):
            calls.append((symbol, timeframe, start_ts, end_ts))
            if len(calls) == 1:  # depth cap: Friday only
                return [make_bar(t) for t in m15_slots(FRI_0015, epoch("2026-11-13T21:45:00"))]
            return [make_bar(t) for t in m15_slots(FRI_0015, SUN_2145)]

        drainer = GapLedgerDrainer(writer, fetch_bars=fetch)
        writer.record_gap("EURUSD", "M15", FRI_0015, SUN_2145, "gap-detected")
        assert drainer.drain_pending()["partial"] == 1

        report = drainer.drain_pending()
        assert report["examined"] == 1, "partial row must be re-picked-up"
        assert report["resolved"] == 1
        assert len(calls) == 2, "re-entry must fetch exactly once more"
        assert writer.gap_rows(statuses=("pending", "partial")) == []
        assert drainer.drain_pending()["examined"] == 0


def trendbar_window_fetch_spy(client):
    # imported lazily to exercise the real adapter
    from adapters.ctrader.collector import trendbar_window_fetch
    return trendbar_window_fetch(client)


# ── borrow wiring (single-connection invariant) ──────────────────────────────


class TestBorrowWiring:
    def test_run_gap_drain_refuses_without_any_client(self, writer):
        with pytest.raises(ValueError, match="single-writer invariant violation"):
            run_gap_drain(writer)

    def test_run_gap_drain_refuses_when_engine_owns_no_session(self, writer):
        cm = ConnectionManager()
        with pytest.raises(SharedConnectionError, match="no engine-owned market session"):
            run_gap_drain(writer, connection_manager=cm)
        assert cm.market_borrows == {}

    def test_run_gap_drain_borrows_resolves_and_releases(self, writer):
        writer.record_gap("EURUSD", "M15", FRI_0015, SUN_2145, "gap-detected")
        wanted = m15_slots(FRI_0015, SUN_2145)
        client = FakeTrendbarClient(
            depth_periods=len(wanted) + 10,
            now_ts=SUN_2145,
            period_seconds=900,
        )
        cm = ConnectionManager()
        cm.register_market_client(client, owner="engine-live-writer")
        report = run_gap_drain(writer, connection_manager=cm)
        assert report["resolved"] == 1
        assert writer.pending_gaps() == []
        assert cm.market_borrows == {}          # released
        assert cm.has_market_client             # engine still owns THE session


# ── new-symbol history backfill (BTCUSD/ETHUSD depth) ────────────────────────


class TestBackfillSymbolHistory:
    def test_full_history_depth_single_request(self, writer):
        # fetch_trendbars serves the newest `count` periods ending NOW, so a
        # single request sized to the 30-day H1 span must land exactly 721
        # bars when the API depth allows it (no chunk walk possible).
        now = epoch("2026-11-15T23:00:00")
        start = now - 30 * SECONDS_PER_DAY
        client = FakeTrendbarClient(depth_periods=10_000, now_ts=now, period_seconds=3600)
        report = backfill_symbol_history(
            writer, client, "BTCUSD", timeframes=("H1",),
            lookback_days=30, now=datetime.fromtimestamp(now, tz=UTC),
        )
        tf = report["timeframes"]["H1"]
        assert tf["capped"] is False
        assert tf["error"] is None
        # [now-30d, now] at H1 = 721 slot-inclusive bars
        assert tf["written"] == 721
        assert tf["achieved_min_ts"] == start
        assert tf["achieved_max_ts"] == now
        assert writer.bar_range("BTCUSD", "H1") == (start, now)

    def test_depth_cap_reported_honestly(self, writer):
        # API depth 600 periods vs 7-day lookback: written depth must be
        # EXACTLY the achieved 599*900s span, capped=True, requested range
        # still recorded — honest evidence, never a silent pass.
        now = epoch("2026-11-15T23:00:00")
        client = FakeTrendbarClient(depth_periods=600, now_ts=now, period_seconds=900)
        report = backfill_symbol_history(
            writer, client, "ETHUSD", timeframes=("M15",),
            lookback_days=7, now=datetime.fromtimestamp(now, tz=UTC),
        )
        tf = report["timeframes"]["M15"]
        assert tf["capped"] is True
        assert tf["written"] == 600
        assert now - tf["achieved_min_ts"] == 599 * 900
        assert tf["achieved_max_ts"] == now
        assert tf["requested_start_ts"] == now - 7 * SECONDS_PER_DAY
        assert tf["error"] is None

    def test_rerun_is_idempotent_on_keys(self, writer):
        now = epoch("2026-11-15T23:00:00")
        client = FakeTrendbarClient(depth_periods=600, now_ts=now, period_seconds=900)
        first = backfill_symbol_history(
            writer, client, "BTCUSD", timeframes=("M15",),
            lookback_days=7, now=datetime.fromtimestamp(now, tz=UTC),
        )
        rows_after_first = len(writer.bar_timestamps(
            "BTCUSD", "M15", now - 7 * SECONDS_PER_DAY, now))
        second = backfill_symbol_history(
            writer, client, "BTCUSD", timeframes=("M15",),
            lookback_days=7, now=datetime.fromtimestamp(now, tz=UTC),
        )
        rows_after_second = len(writer.bar_timestamps(
            "BTCUSD", "M15", now - 7 * SECONDS_PER_DAY, now))
        assert rows_after_first == rows_after_second
        assert first["timeframes"]["M15"]["written"] == second["timeframes"]["M15"]["written"]


# ── card efdc0d3b (B): H4 in the backfill/gap-drain timeframe constants ──────


class TestH4BackfillLane:
    def test_default_double_check_timeframes_include_h4(self):
        # The gap-drain/double-check constants must sweep H4 (card efdc0d3b B).
        assert DEFAULT_DOUBLE_CHECK_TIMEFRAMES == ("M15", "M30", "H1", "H4")

    def test_h4_full_history_depth_single_request(self, writer):
        # Same single-request shape as the H1 lane, at H4 granularity: a
        # 30-day lookback at 4h periods = 180 periods + 1 slot-inclusive
        # bar = 181 bars when the fake API depth allows it.
        now = epoch("2026-11-15T23:00:00")
        start = now - 30 * SECONDS_PER_DAY
        client = FakeTrendbarClient(
            depth_periods=10_000, now_ts=now, period_seconds=14400
        )
        report = backfill_symbol_history(
            writer, client, "XAUUSD", timeframes=("H4",),
            lookback_days=30, now=datetime.fromtimestamp(now, tz=UTC),
        )
        tf = report["timeframes"]["H4"]
        assert tf["capped"] is False
        assert tf["error"] is None
        assert tf["written"] == 181
        assert tf["achieved_min_ts"] == start
        assert tf["achieved_max_ts"] == now
        assert writer.bar_range("XAUUSD", "H4") == (start, now)
        # The fake client must have been called with period 240 (H4).
        assert client.calls[0][1] == 240

    def test_h4_hole_ledgered_then_drained_via_paged_fake_client(self, writer):
        # H4 rides the same paged fetch_trendbars window-fetch seam: a
        # one-bar H4 hole inside an otherwise full window is ledgered by
        # the daily double-check and resolved by the fake client's page.
        now = datetime.fromtimestamp(SUN_2145, tz=UTC)
        # Expected H4 slots are epoch-aligned 4h multiples, so align the
        # crafted window to 14400s to keep the hole the ONLY missing slot.
        end_ts = (SUN_2145 // 14_400) * 14_400
        start_ts = ((SUN_2145 - 7 * SECONDS_PER_DAY) // 14_400) * 14_400
        slots = list(range(start_ts, end_ts + 1, 14_400))
        hole = slots[10]
        writer.upsert_backfill_bars(
            "EURUSD", "H4", [make_bar(t) for t in slots if t != hole]
        )
        client = FakeTrendbarClient(
            depth_periods=100, now_ts=hole, period_seconds=14_400
        )
        client.fetch_trendbars = lambda s, m, c: fake_bars([hole])
        report = run_daily_double_check(
            writer, market_client=client, symbols=("EURUSD",),
            timeframes=("H4",), lookback_days=7, now=now,
        )
        assert len(report["ledgered"]) == 1, report["ledgered"]
        row = report["ledgered"][0]
        assert row["gap_start_ts"] == hole
        assert row["gap_end_ts"] == hole
        assert report["drain"]["resolved"] == 1
        assert writer.pending_gaps() == []


# ── daily double-check pass ──────────────────────────────────────────────────


class TestDailyDoubleCheck:
    @staticmethod
    def _open_m15_slots(start_ts, end_ts):
        from adapters.ctrader.market_hours import is_forex_market_closed
        return [
            t for t in m15_slots(start_ts, end_ts)
            if not is_forex_market_closed(datetime.fromtimestamp(t, tz=UTC))
        ]

    def test_ledgers_hole_then_drain_resolves(self, writer):
        now = datetime.fromtimestamp(SUN_2145, tz=UTC)
        start_ts = SUN_2145 - 7 * SECONDS_PER_DAY
        hole = [FRI_0015, FRI_0015 + 900, FRI_0015 + 2 * 900]
        # fill EVERY open-market M15 slot of the lookback except the crafted
        # hole (backfill-source writes: no continuity side effects)
        fill = [t for t in self._open_m15_slots(start_ts, SUN_2145) if t not in set(hole)]
        writer.upsert_backfill_bars("EURUSD", "M15", [make_bar(t) for t in fill])

        client = FakeTrendbarClient(depth_periods=100, now_ts=hole[-1], period_seconds=900)
        client.fetch_trendbars = lambda s, m, c: fake_bars(hole)
        report = run_daily_double_check(
            writer, market_client=client, symbols=("EURUSD",),
            timeframes=("M15",), lookback_days=7, now=now,
        )
        assert len(report["ledgered"]) == 1, report["ledgered"]
        row = report["ledgered"][0]
        assert row["gap_start_ts"] == FRI_0015
        assert row["gap_end_ts"] == FRI_0015 + 2 * 900
        assert report["drain"]["resolved"] == 1
        assert writer.pending_gaps() == []

    def test_skips_slices_with_no_bars_at_all(self, writer):
        now = datetime.fromtimestamp(SUN_2145, tz=UTC)
        report = run_daily_double_check(
            writer, market_client=FakeTrendbarClient(10, SUN_2145, 900),
            symbols=("USDJPY",), timeframes=("M15",), lookback_days=7, now=now,
        )
        assert report["ledgered"] == []

    def test_crypto_double_check_uses_calendar_units(self, writer):
        now = datetime.fromtimestamp(SUN_2145, tz=UTC)
        # BTCUSD has exactly one bar on every in-window calendar day EXCEPT
        # Saturday Nov 14: D6 calendar-day semantics must ledger ONE day-unit
        # for Sat only (a bar-less Saturday is a real crypto gap, not a seam).
        per_day = [
            epoch("2026-11-08T22:00:00"),  # window starts Nov8 21:45
            epoch("2026-11-09T12:00:00"),
            epoch("2026-11-10T12:00:00"),
            epoch("2026-11-11T12:00:00"),
            epoch("2026-11-12T12:00:00"),
            epoch("2026-11-13T12:00:00"),
            SUN_2145,                       # Sunday Nov15
        ]
        writer.upsert_backfill_bars(
            "BTCUSD", "M15", [make_bar(t, price=90_000) for t in per_day]
        )
        client = FakeTrendbarClient(depth_periods=10, now_ts=SUN_2145, period_seconds=900)
        client.fetch_trendbars = lambda s, m, c: fake_bars([epoch("2026-11-14T12:00:00")])
        report = run_daily_double_check(
            writer, market_client=client, symbols=("BTCUSD",),
            timeframes=("M15",), lookback_days=7, now=now,
        )
        assert len(report["ledgered"]) == 1
        row = report["ledgered"][0]
        assert row["gap_start_ts"] == epoch("2026-11-14T00:00:00")
        assert row["gap_end_ts"] == epoch("2026-11-14T23:59:59")
        assert report["drain"]["resolved"] == 1
        assert writer.pending_gaps() == []


# ── seeded-gap lifecycle (the /tmp drill path, end to end) ───────────────────


class TestSeededGapLifecycle:
    def test_pending_then_superseded_by_late_bars_then_resolved(self, writer):
        """The full Rin L3 acid path on a scratch DuckDB:
        1. seeded pending gap with NO fetch available → stays pending;
        2. late/live bars later cover the window → re-drain marks it
           superseded WITHOUT any fetch (never re-backfill covered ranges);
        3. a fresh seeded gap IS backfilled through the engine writer →
           resolved with source='backfill' rows.
        """
        window = m15_slots(FRI_0015, FRI_0015 + 900 * 11)  # 12 slots
        writer.record_gap("EURUSD", "M15", window[0], window[-1], "gap-detected")

        # 1. no fetch → honest pending
        report = GapLedgerDrainer(writer, fetch_bars=None).drain_pending()
        assert report["pending"] == 1

        # 2. late bars cover the window while the row is still pending
        writer.upsert_backfill_bars("EURUSD", "M15", [make_bar(t) for t in window])
        report = GapLedgerDrainer(writer, fetch_bars=None).drain_pending()
        assert report["superseded"] == 1
        assert writer.pending_gaps() == []

        # 3. fresh seeded gap gets backfilled through the engine path
        hole = m15_slots(window[-1] + 900, window[-1] + 900 * 3)
        writer.record_gap("EURUSD", "M15", hole[0], hole[-1], "stale-replay-refused")
        report = GapLedgerDrainer(
            writer, fetch_bars=lambda s, tf, a, b: [make_bar(t) for t in hole],
        ).drain_pending()
        assert report["resolved"] == 1
        rows = writer.gap_rows(statuses=("resolved",))
        assert {r["status"] for r in rows} == {"resolved"}
        assert writer.bar_timestamps("EURUSD", "M15", hole[0], hole[-1]) == set(hole)
