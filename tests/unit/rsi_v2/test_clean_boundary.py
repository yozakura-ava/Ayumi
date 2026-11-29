"""clean_boundary tests (B6-1 m2, card 217e0657) — the shared sustained-
clean predicate (single source of truth, round-3 amendment 2).

Pins: the criterion constants (watcher-aligned), freshness ceiling, ≥30min
sustain, the ≥2 consecutive on-schedule burst-defeating floor (±30s of the
5-min boundary — the round-2 amendment that supersedes the ≥2-closes-only
form), mechanical timestamp derivation vs supplied freshness consistency,
and purity/determinism (same evidence → identical verdict).
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import clean_boundary as CB  # noqa: E402


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _readings(*, count=8, base=None, close_offset_seconds=0,
              freshness_seconds=120, gap_minutes=5, supply_freshness=True):
    """count readings, every gap_minutes, bar closes close_offset_seconds
    off the 5-min boundary, observed freshness_seconds after the close."""
    base = base or datetime(2026, 3, 3, 9, 0, 0, tzinfo=timezone.utc)
    out = []
    for i in range(count):
        close = base + timedelta(minutes=gap_minutes * i)
        observed = close + timedelta(seconds=freshness_seconds)
        row = {"observed_at_utc": _iso(observed),
               "bar_close_utc": _iso(close + timedelta(
                   seconds=close_offset_seconds))}
        if supply_freshness:
            row["freshness_seconds"] = freshness_seconds - close_offset_seconds
        out.append(row)
    return out


def _evidence(readings, symbol="XAUUSD"):
    return {"symbols": {symbol: {"readings": readings}}}


# ---------------------------------------------------------------------------
# constants (watcher-aligned; round-2 amendment 1)
# ---------------------------------------------------------------------------
def test_criterion_constants_are_the_single_source():
    assert CB.MAX_FRESHNESS_SECONDS == 330
    assert CB.SUSTAIN_MINUTES == 30
    assert CB.ON_SCHEDULE_TOLERANCE_SECONDS == 30
    assert CB.REQUIRED_ON_SCHEDULE_CLOSES == 2
    assert CB.M5_BOUNDARY_SECONDS == 300
    assert CB.FRESHNESS_DERIVED_TOLERANCE_SECONDS == 2


def test_clean_evidence_passes_all_symbols():
    verdict = CB.evaluate_sustained_clean(
        {"symbols": {"XAUUSD": {"readings": _readings()},
                     "EURUSD": {"readings": _readings()}}})
    assert verdict["status"] == "ok"
    assert verdict["refused_symbols"] == []
    assert all(s["status"] == "ok" for s in verdict["symbols"])


def test_freshness_breach_refuses_named_reason():
    readings = _readings(freshness_seconds=331)
    verdict = CB.evaluate_sustained_clean(_evidence(readings))
    assert verdict["status"] == "refused"
    assert "330s ceiling" in verdict["symbols"][0]["reasons"][0]


def test_span_below_thirty_minutes_refuses():
    verdict = CB.evaluate_sustained_clean(
        _evidence(_readings(count=5)))  # 5 readings x 5min = 20min span
    assert verdict["status"] == "refused"
    assert any("20.0min" in r for r in verdict["symbols"][0]["reasons"])


def test_burst_pattern_two_fresh_readings_forty_minutes_apart_refuses():
    """The 2026-11-24 burst shape (hardening amendment 4a): momentarily-
    fresh bars ~40min apart pass freshness + span but FAIL the on-schedule
    consecutive-close floor — exactly the instant-check hole."""
    base = datetime(2026, 3, 3, 9, 0, 0, tzinfo=timezone.utc)
    readings = _readings(count=2, base=base, close_offset_seconds=47,
                         gap_minutes=40)
    verdict = CB.evaluate_sustained_clean(_evidence(readings))
    assert verdict["status"] == "refused"
    assert any("burst-defeating floor" in r
               for r in verdict["symbols"][0]["reasons"])


def test_on_schedule_tolerance_is_mechanical_thirty_seconds():
    # +29s off boundary: on-schedule → consecutive boundary slots → ok
    ok = CB.evaluate_sustained_clean(
        _evidence(_readings(close_offset_seconds=29)))
    assert ok["status"] == "ok"
    assert ok["symbols"][0]["max_consecutive_on_schedule"] >= \
        CB.REQUIRED_ON_SCHEDULE_CLOSES
    # +31s off boundary: NOT on-schedule → floor unmet → refused
    refused = CB.evaluate_sustained_clean(
        _evidence(_readings(close_offset_seconds=31)))
    assert refused["status"] == "refused"


def test_consecutive_boundary_slots_required_same_slot_counts_once():
    # two closes on the SAME boundary slot (12:05:00 + 12:05:10) → once
    base = datetime(2026, 3, 3, 12, 5, 0, tzinfo=timezone.utc)
    r1 = {"observed_at_utc": _iso(base + timedelta(seconds=120)),
          "bar_close_utc": _iso(base), "freshness_seconds": 120}
    r2 = {"observed_at_utc": _iso(base + timedelta(seconds=130)),
          "bar_close_utc": _iso(base + timedelta(seconds=10)),
          "freshness_seconds": 120}
    verdict = CB.evaluate_sustained_clean(_evidence([r1, r2]))
    assert verdict["status"] == "refused"
    assert verdict["symbols"][0]["max_consecutive_on_schedule"] == 1


def test_supplied_freshness_contradicting_timestamps_raises():
    readings = _readings()
    readings[2]["freshness_seconds"] = 10  # timestamps say 120s
    with pytest.raises(CB.BoundaryError, match="contradicts"):
        CB.evaluate_sustained_clean(_evidence(readings))


def test_bar_close_after_observed_raises():
    readings = _readings()
    readings[0]["bar_close_utc"] = _iso(datetime(2027, 1, 1, tzinfo=timezone.utc))
    with pytest.raises(CB.BoundaryError, match="not chronological"):
        CB.evaluate_sustained_clean(_evidence(readings))


def test_readings_out_of_order_raise():
    readings = _readings()
    readings[1], readings[2] = readings[2], readings[1]
    with pytest.raises(CB.BoundaryError, match="chronological observed_at_utc"):
        CB.evaluate_sustained_clean(_evidence(readings))


def test_malformed_evidence_raises():
    with pytest.raises(CB.BoundaryError, match="symbols"):
        CB.evaluate_sustained_clean({"nope": {}})
    with pytest.raises(CB.BoundaryError, match="readings"):
        CB.evaluate_sustained_clean({"symbols": {"XAUUSD": {}}})
    with pytest.raises(CB.BoundaryError, match="not ISO-parseable"):
        CB.evaluate_sustained_clean(_evidence(
            [{"observed_at_utc": "not-a-date", "bar_close_utc": "x"}]))


def test_predicate_is_pure_and_deterministic():
    ev = _evidence(_readings())
    a = CB.evaluate_sustained_clean(ev)
    b = CB.evaluate_sustained_clean(_evidence(_readings()))
    assert a == b
    assert a["criterion"]["max_freshness_seconds"] == 330
