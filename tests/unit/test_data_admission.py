"""Data-depth admission rules incl. the full-window experiment override.

Card aa278334-c595-4c9f-9d03-9d8a4b7c659c (M5 pre-flight, I-13): the
full IS-window walk capability. Pins:

* DEFAULT path is byte-identical to the pre-card engine behaviour:
  ``MIN_BARS`` / ``catalog.ADMISSION_MIN_BARS`` literals unchanged, an
  H1 7,999-bar fixture is rejected exactly as before.
* OVERRIDE path: the same fixture is ADMITTED with the explicit
  ``full_window=True`` flag at BOTH cap sites, the bypass is LOUD
  (``FULL-WINDOW-BYPASS`` statement in reasons / status summary), the
  ``MIN_WINDOW_MONTHS`` time-depth floor is RETAINED even unbounded,
  and unknown timeframes still FAIL CLOSED under the override.
* M30 (derived-CSV lane, card 211aed5f) is covered identically at the
  catalog site.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from forex_bot.data_admission import (
    DAYS_PER_MONTH,
    FULL_WINDOW_BYPASS_PREFIX,
    MIN_BARS,
    MIN_WINDOW_MONTHS,
    AdmissionStatus,
    DataDepthError,
    assert_admitted,
    check_admission,
    evaluate_rules,
)
from forex_bot.factory.templates.catalog import (
    ADMISSION_MIN_BARS,
    evaluate_admission,
)

# ── Fixtures ──────────────────────────────────────────────────────────────────

#: H1 fixture below the 8,000-bar floor but spanning >= 12 months of TIME
#: (the OR-branch already admits it by months; used to isolate the bar
#: cap we use a fixture that spans < 12 months too where stated).
BARS_BELOW_H1_FLOOR = 7_999

#: Window of ~13 months in fractional months (>= MIN_WINDOW_MONTHS).
MONTHS_DEEP = MIN_WINDOW_MONTHS + 1.0

#: Window of ~6 months (< MIN_WINDOW_MONTHS) — too shallow in TIME.
MONTHS_SHALLOW = 6.0


class _FakeCursor:
    """Duck-typed DB cursor returning one canned (count, first, last) row."""

    def __init__(self, row):
        self._row = row

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *_a, **_kw):  # noqa: ANN001 - stub
        pass

    def fetchone(self):
        return self._row


class _FakeConn:
    """Duck-typed psycopg connection for ``fetch_depth``."""

    def __init__(self, row):
        self._row = row

    def cursor(self):
        return _FakeCursor(self._row)


def _fake_conn(count: int, months: float):
    """Connection whose market_bars span is ``months`` months deep."""
    last = datetime(2026, 6, 1, tzinfo=timezone.utc)
    first = last - timedelta(days=months * DAYS_PER_MONTH)
    return _FakeConn((count, first, last))


# ── 1. Default-path pins (module dicts byte-identical) ────────────────────────


class TestDefaultPathPins:
    def test_min_bars_literal_unchanged(self):
        assert MIN_BARS == {"H1": 8_000, "M15": 20_000, "M5": 50_000}

    def test_catalog_admission_min_bars_literal_unchanged(self):
        assert ADMISSION_MIN_BARS == {
            "H1": 8_000, "M30": 10_000, "M15": 20_000, "M5": 50_000,
        }

    def test_h1_below_floor_rejected_on_default_path(self):
        passed, reasons = evaluate_rules("H1", BARS_BELOW_H1_FLOOR, MONTHS_SHALLOW)
        assert passed is False
        assert any(
            f"bar_count {BARS_BELOW_H1_FLOOR} < 8000 minimum for H1" == r
            for r in reasons
        )

    def test_catalog_h1_below_floor_rejected_on_default_path(self):
        passed, reasons = evaluate_admission(
            "H1", BARS_BELOW_H1_FLOOR, MONTHS_SHALLOW
        )
        assert passed is False
        assert any(
            f"bar_count {BARS_BELOW_H1_FLOOR} < 8000 minimum for H1" == r
            for r in reasons
        )

    def test_default_reason_messages_unchanged(self):
        # Byte-identical default reasons: unknown-TF message lists MIN_BARS keys.
        passed, reasons = evaluate_rules("H4", 500_000)
        assert passed is False
        assert reasons == [
            "unknown timeframe 'H4' (allowed: ['H1', 'M15', 'M5'])"
        ]

    def test_default_check_admission_status_unchanged(self):
        status = check_admission(
            _fake_conn(BARS_BELOW_H1_FLOOR, MONTHS_SHALLOW), "XAUUSD", "H1"
        )
        assert isinstance(status, AdmissionStatus)
        assert status.passed is False
        assert status.full_window is False
        assert status.summary().startswith("ADMISSION-FAILED XAUUSD/H1")
        with pytest.raises(DataDepthError):
            assert_admitted(_fake_conn(BARS_BELOW_H1_FLOOR, MONTHS_SHALLOW), "XAUUSD", "H1")


# ── 2. Override path: same fixture ADMITTED at BOTH sites ────────────────────


class TestOverridePath:
    def test_engine_site_admits_below_floor_with_full_window(self):
        passed, reasons = evaluate_rules(
            "H1", BARS_BELOW_H1_FLOOR, MONTHS_DEEP, full_window=True
        )
        assert passed is True
        assert any(r.startswith(FULL_WINDOW_BYPASS_PREFIX) for r in reasons)

    def test_catalog_site_admits_below_floor_with_full_window(self):
        passed, reasons = evaluate_admission(
            "H1", BARS_BELOW_H1_FLOOR, MONTHS_DEEP, full_window=True
        )
        assert passed is True
        assert any(r.startswith(FULL_WINDOW_BYPASS_PREFIX) for r in reasons)

    def test_assert_admitted_passes_with_full_window(self):
        status = assert_admitted(
            _fake_conn(BARS_BELOW_H1_FLOOR, MONTHS_DEEP), "XAUUSD", "H1",
            full_window=True,
        )
        assert status.passed is True
        assert status.full_window is True

    def test_bar_count_zero_still_admitted_when_time_deep(self):
        # Full IS window may be tiny in bars (sparse feed) — the cap is gone.
        passed, _ = evaluate_rules("H1", 0, MONTHS_DEEP, full_window=True)
        assert passed is True


# ── 3. MIN_WINDOW_MONTHS retention (time floor kept even unbounded) ──────────


class TestTimeFloorRetention:
    def test_too_shallow_window_rejected_even_unbounded_engine(self):
        passed, reasons = evaluate_rules(
            "H1", BARS_BELOW_H1_FLOOR, MONTHS_SHALLOW, full_window=True
        )
        assert passed is False
        assert any("window span" in r for r in reasons)

    def test_too_shallow_window_rejected_even_unbounded_catalog(self):
        passed, reasons = evaluate_admission(
            "H1", BARS_BELOW_H1_FLOOR, MONTHS_SHALLOW, full_window=True
        )
        assert passed is False
        assert any("window span" in r for r in reasons)

    def test_missing_window_rejected_even_unbounded(self):
        passed, reasons = evaluate_rules(
            "H1", BARS_BELOW_H1_FLOOR, None, full_window=True
        )
        assert passed is False
        assert any("window span unavailable" in r for r in reasons)

    def test_assert_admitted_still_raises_on_shallow_full_window(self):
        with pytest.raises(DataDepthError):
            assert_admitted(
                _fake_conn(BARS_BELOW_H1_FLOOR, MONTHS_SHALLOW), "XAUUSD", "H1",
                full_window=True,
            )


# ── 4. Unknown timeframe fail-closed under override ──────────────────────────


class TestUnknownTimeframeFailClosed:
    def test_engine_site_unknown_tf_fails_closed_under_override(self):
        passed, reasons = evaluate_rules("M7", 100_000, MONTHS_DEEP, full_window=True)
        assert passed is False
        assert any("unknown timeframe" in r for r in reasons)

    def test_catalog_site_unknown_tf_fails_closed_under_override(self):
        # H4 is unknown to ADMISSION_MIN_BARS (H1/M30/M15/M5 only).
        passed, reasons = evaluate_admission(
            "H4", 100_000, MONTHS_DEEP, full_window=True
        )
        assert passed is False
        assert any("unknown timeframe" in r for r in reasons)


# ── 5. Loud bypass recorded ───────────────────────────────────────────────────


class TestLoudBypassRecorded:
    def test_bypass_statement_names_floor_and_card(self):
        passed, reasons = evaluate_rules(
            "H1", BARS_BELOW_H1_FLOOR, MONTHS_DEEP, full_window=True
        )
        assert passed is True
        bypass = next(
            r for r in reasons if r.startswith(FULL_WINDOW_BYPASS_PREFIX)
        )
        assert "bar-count floor 8000 for H1 bypassed" in bypass
        assert "aa278334-c595-4c9f-9d03-9d8a4b7c659c" in bypass
        assert "MIN_WINDOW_MONTHS=12 time-depth floor retained" in bypass

    def test_bypass_statement_in_status_summary(self):
        status = check_admission(
            _fake_conn(BARS_BELOW_H1_FLOOR, MONTHS_DEEP), "XAUUSD", "H1",
            full_window=True,
        )
        assert status.passed is True
        assert status.full_window is True
        assert FULL_WINDOW_BYPASS_PREFIX in status.summary()
        assert status.summary().startswith("ADMITTED XAUUSD/H1")

    def test_no_bypass_statement_on_default_path(self):
        # The default path never claims a bypass.
        status = check_admission(
            _fake_conn(9_000, MONTHS_DEEP), "XAUUSD", "H1"
        )
        assert status.passed is True
        assert status.full_window is False
        assert FULL_WINDOW_BYPASS_PREFIX not in status.summary()


# ── 6. M30 coverage (derived-CSV lane, catalog site only) ─────────────────────


class TestM30Coverage:
    def test_m30_default_reject_below_10k_floor(self):
        passed, reasons = evaluate_admission("M30", 9_999, MONTHS_SHALLOW)
        assert passed is False
        assert any(
            "bar_count 9999 < 10000 minimum for M30" == r for r in reasons
        )

    def test_m30_full_window_admits_below_floor(self):
        passed, reasons = evaluate_admission(
            "M30", 9_999, MONTHS_DEEP, full_window=True
        )
        assert passed is True
        bypass = next(
            r for r in reasons if r.startswith(FULL_WINDOW_BYPASS_PREFIX)
        )
        assert "bar-count floor 10000 for M30 bypassed" in bypass

    def test_m30_full_window_keeps_time_floor(self):
        passed, _ = evaluate_admission("M30", 9_999, MONTHS_SHALLOW, full_window=True)
        assert passed is False

    def test_m30_unknown_at_engine_site(self):
        # M30 is a derived-CSV timeframe only: the ENGINE table has no M30
        # entry, so it fails closed there even with the override.
        passed, _ = evaluate_rules("M30", 100_000, MONTHS_DEEP, full_window=True)
        assert passed is False
