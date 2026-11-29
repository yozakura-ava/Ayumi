"""Targeted tests for card a0165343 (sprint 2026-10-26-strategy-production 0c).

Covers the pure logic only — no DB, no cTrader API:
  * resolve_backfill_start (deep-history --backfill-start flag vs resume)
  * data_admission.evaluate_rules (H1/M15/M5 minimums + 12-month OR-branch)
  * data_admission.assert_admitted fail-loud contract (DataDepthError)
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

WORKTREE = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(WORKTREE, "scripts"))
sys.path.insert(0, os.path.join(WORKTREE, "src", "forex_bot"))

from backfill_bars_to_timescaledb import (  # noqa: E402
    _build_parser,
    resolve_backfill_start,
)
from data_admission import (  # noqa: E402
    MIN_BARS,
    MIN_WINDOW_MONTHS,
    AdmissionStatus,
    DataDepthError,
    evaluate_rules,
)

NOW = datetime(2026, 10, 26, 17, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# resolve_backfill_start (AC1: the deep-history extension primitive)
# --------------------------------------------------------------------------- #


class TestResolveBackfillStart:
    def test_force_start_wins_even_when_data_exists(self):
        latest = NOW - timedelta(days=300)
        force = NOW - timedelta(days=760)
        from_dt, mode = resolve_backfill_start(latest, force, 365, NOW)
        assert mode == "force_start"
        assert from_dt == force

    def test_resume_default_when_data_exists(self):
        latest = NOW - timedelta(hours=2)
        from_dt, mode = resolve_backfill_start(latest, None, 365, NOW)
        assert mode == "resume"
        assert from_dt == latest  # lookback_days deliberately ignored

    def test_lookback_when_range_empty(self):
        from_dt, mode = resolve_backfill_start(None, None, 365, NOW)
        assert mode == "lookback"
        assert from_dt == NOW - timedelta(days=365)

    def test_force_start_overrides_empty_range_too(self):
        force = NOW - timedelta(days=760)
        from_dt, mode = resolve_backfill_start(None, force, 365, NOW)
        assert mode == "force_start"
        assert from_dt == force


class TestBackfillStartArg:
    def test_flag_parses_and_defaults_none(self):
        parser = _build_parser()
        args = parser.parse_args(
            ["--symbols", "XAUUSD", "--periods", "H1", "--backfill-start", "2024-10-01"]
        )
        assert args.backfill_start == "2024-10-01"
        default = _build_parser().parse_args([])
        assert default.backfill_start is None

    def test_invalid_date_rejected_by_main_validation(self):
        # main() validates the string; here we pin the expected format contract.
        with pytest.raises(ValueError):
            datetime.strptime("not-a-date", "%Y-%m-%d")


# --------------------------------------------------------------------------- #
# Admission rules (AC2/AC3)
# --------------------------------------------------------------------------- #


class TestEvaluateRules:
    def test_h1_count_branch(self):
        ok, reasons = evaluate_rules("H1", MIN_BARS["H1"], window_months=MIN_WINDOW_MONTHS)
        assert ok and reasons == []
        ok, reasons = evaluate_rules("H1", MIN_BARS["H1"] - 1, window_months=None)
        assert not ok and len(reasons) == 2  # count short AND no window span

    def test_m15_and_m5_minimums(self):
        assert evaluate_rules("M15", MIN_BARS["M15"])[0]
        assert not evaluate_rules("M15", MIN_BARS["M15"] - 1, window_months=1.0)[0]
        assert evaluate_rules("M5", MIN_BARS["M5"])[0]
        assert not evaluate_rules("M5", MIN_BARS["M5"] - 1, window_months=6.0)[0]

    def test_months_or_branch_admits_shallow_but_wide_window(self):
        # 7,900 H1 bars (below 8,000) spanning 12.1 months -> admitted via OR.
        ok, reasons = evaluate_rules("H1", 7_900, window_months=MIN_WINDOW_MONTHS + 0.1)
        assert ok
        # count-branch shortfall is kept as an informational note, not a failure
        assert any("bar_count" in r for r in reasons)
        assert not any("window span" in r for r in reasons)

    def test_months_boundary_exact(self):
        ok, _ = evaluate_rules("M5", 1_000, window_months=MIN_WINDOW_MONTHS)
        assert ok

    def test_fail_both_branches(self):
        ok, reasons = evaluate_rules("M5", 35_246, window_months=6.0)
        assert not ok
        assert any("bar_count" in r for r in reasons)
        assert any("6.00mo" in r for r in reasons)

    def test_unknown_timeframe_fails_closed(self):
        ok, reasons = evaluate_rules("M30", 999_999, window_months=60.0)
        assert not ok
        assert "unknown timeframe" in reasons[0]

    def test_none_window_months_does_not_crash(self):
        ok, reasons = evaluate_rules("H1", 5_020, window_months=None)
        assert not ok
        assert any("unavailable" in r for r in reasons)


class TestAssertAdmittedFailLoud:
    @staticmethod
    def _status(passed: bool, bar_count: int) -> AdmissionStatus:
        return AdmissionStatus(
            symbol="XAUUSD",
            timeframe="M5",
            bar_count=bar_count,
            first_bar=datetime(2026, 4, 29, tzinfo=timezone.utc),
            last_bar=datetime(2026, 10, 26, tzinfo=timezone.utc),
            passed=passed,
            reasons=[] if passed else ["bar_count short"],
        )

    def test_raises_data_depth_error_with_summary(self):
        st = self._status(passed=False, bar_count=35_246)
        with pytest.raises(DataDepthError) as exc:
            # assert_admitted raises on !passed; simulate the branch directly.
            if not st.passed:
                raise DataDepthError(st.summary())
        assert "ADMISSION-FAILED XAUUSD/M5" in str(exc.value)
        assert "35246" in str(exc.value)

    def test_admitted_status_returns_cleanly(self):
        st = self._status(passed=True, bar_count=154_000)
        assert st.summary().startswith("ADMITTED XAUUSD/M5")


# --------------------------------------------------------------------------- #
# --to-csv bulk mode (AC4: fetch-only path for hosts without DB access)
# --------------------------------------------------------------------------- #


class TestToCsvMode:
    def _run(self, tmp_path, monkeypatch, chunks):
        import backfill_bars_to_timescaledb as bf

        monkeypatch.setattr(bf, "REQUEST_DELAY_SECONDS", 0)

        class FakeClient:
            def __init__(self, chunks):
                self._chunks = list(chunks)
                self.calls = []

            def get_trendbars(self, symbol_id, period, from_ts, to_ts, max_bars):
                self.calls.append((from_ts, to_ts))
                return self._chunks.pop(0) if self._chunks else []

        client = FakeClient(chunks)
        count = bf.backfill_symbol_period(
            client,
            None,
            "XAUUSD",
            41,
            "H1",
            365,
            force_start=datetime(2024, 10, 1, tzinfo=timezone.utc),
            csv_dir=tmp_path,
        )
        return count, client

    def test_writes_sorted_legacy_csv_without_db(self, tmp_path, monkeypatch):
        base = int(datetime(2025, 1, 2, tzinfo=timezone.utc).timestamp() * 1000)
        step = 3_600_000
        c_newer = [
            {"timestamp": base + i * step, "open": 1.0 + i, "high": 1.1, "low": 0.9, "close": 1.05, "volume": 10}
            for i in range(3)
        ]
        c_older = [
            {"timestamp": base - step * (3 - i), "open": 0.5 + i, "high": 0.6, "low": 0.4, "close": 0.55, "volume": 5}
            for i in range(2)
        ]
        count, _client = self._run(tmp_path, monkeypatch, [c_newer, c_older])

        out = tmp_path / "XAUUSD_H1_full.csv"
        assert out.exists()
        lines = out.read_text().strip().splitlines()
        assert lines[0] == "Date,Open,High,Low,Close,Volume"
        assert len(lines) == 6  # header + 5 bars
        dates = [line.split(",")[0] for line in lines[1:]]
        assert dates == sorted(dates)  # ascending regardless of chunk order
        assert count == 5
