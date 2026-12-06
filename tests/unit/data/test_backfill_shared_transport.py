"""Card b9da7de3: legacy backfill uses only the injected shared transport.

Scoped tests (HR5): the legacy HistoricalDataBackfill must never construct a
private cTrader client, must aggregate bars from the collector's
history_fetch contract, and must refuse to run alongside a live collector.

Card 14fea817 (child A) — hermetic collector seam: the live collector daemon
runs on the build host, so the guard's /proc scan always sees it. The guard's
other-process detection is therefore a seam (``data.backfill.
live_collector_pids``) that these tests pin, and the collector-dependent
preconditions are expressed as an explicit skip (see
``tests.conftest.skip_if_live_collector_present``) rather than as a failure.
"""

import importlib.util
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from data import backfill as backfill_module
from data.backfill import (
    CollectorLiveError,
    HistoricalDataBackfill,
    ensure_no_live_collector,
)
from tests.conftest import (
    HERMETIC_ENV_FLAG,
    hermetic_mode_enabled,
    live_collector_pids,
    skip_if_live_collector_present,
)

NOW = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)

# A PID that cannot collide with a real process in the hermetic tests.
FAKE_COLLECTOR_PID = 424242


def _ticks(start, hours=3, per_hour=60):
    rows = []
    for i in range(hours * per_hour):
        ts = start + pd.Timedelta(minutes=i)
        rows.append({"ts": ts.isoformat(), "bid": 1.0, "ask": 1.0002})
    return rows


@pytest.fixture
def no_other_collector(monkeypatch):
    """Pin the guard's other-process detection to 'nothing live'.

    The guard is fail-closed by default; pinning the detection seam keeps
    these tests hermetic (independent of the host's process table) without
    relaxing the guard itself.
    """
    monkeypatch.setattr(backfill_module, "live_collector_pids", lambda: [])


def test_no_private_ctrader_client_import():
    spec = importlib.util.find_spec("data.backfill")
    src = open(spec.origin).read()
    assert "CTraderOpenApiClient" not in src
    assert "cTraderCredentials" not in src
    assert "calculate_chunks" not in src


def test_guard_refuses_in_process_collector(monkeypatch):
    """The in-process collector check is never relaxed — not even hermetically."""
    monkeypatch.setenv("AYUMI_COLLECTOR", "1")
    with pytest.raises(CollectorLiveError):
        ensure_no_live_collector()


def test_guard_allows_no_collector(monkeypatch, no_other_collector):
    monkeypatch.setenv("AYUMI_COLLECTOR", "0")
    ensure_no_live_collector()  # must not raise


# ---------------------------------------------------------------------------
# Card 14fea817 (child A): the hermetic seam itself.
# ---------------------------------------------------------------------------


def test_seam_default_guard_raises_when_other_collector_is_live(monkeypatch):
    """Flag unset -> the guard stays fail-closed for a live collector process."""
    monkeypatch.delenv(HERMETIC_ENV_FLAG, raising=False)
    monkeypatch.setenv("AYUMI_COLLECTOR", "0")
    monkeypatch.setattr(
        backfill_module, "live_collector_pids", lambda: [FAKE_COLLECTOR_PID]
    )
    with pytest.raises(CollectorLiveError):
        ensure_no_live_collector()


def test_seam_hermetic_flag_relaxes_other_process_detection(monkeypatch):
    """Flag set -> only the other-process detection is relaxed."""
    monkeypatch.setenv(HERMETIC_ENV_FLAG, "1")
    monkeypatch.setenv("AYUMI_COLLECTOR", "0")
    monkeypatch.setattr(
        backfill_module, "live_collector_pids", lambda: [FAKE_COLLECTOR_PID]
    )
    assert hermetic_mode_enabled() is True
    ensure_no_live_collector()  # must not raise


def test_seam_in_process_collector_still_raises_under_hermetic_flag(monkeypatch):
    """The in-process check stays fail-closed even under the hermetic flag."""
    monkeypatch.setenv(HERMETIC_ENV_FLAG, "1")
    monkeypatch.setenv("AYUMI_COLLECTOR", "1")
    monkeypatch.setattr(
        backfill_module, "live_collector_pids", lambda: [FAKE_COLLECTOR_PID]
    )
    with pytest.raises(CollectorLiveError):
        ensure_no_live_collector()


def test_seam_skip_helper_skips_with_reason_under_hermetic_flag(monkeypatch):
    """With the flag set, a live collector becomes an explicit skip + reason."""
    monkeypatch.setenv(HERMETIC_ENV_FLAG, "1")
    monkeypatch.setattr(
        "tests.conftest.live_collector_pids", lambda: [FAKE_COLLECTOR_PID]
    )
    with pytest.raises(pytest.skip.Exception) as excinfo:
        skip_if_live_collector_present("guard precondition")
    reason = str(excinfo.value)
    assert "live collector" in reason
    assert str(FAKE_COLLECTOR_PID) in reason
    assert "guard precondition" in reason


def test_seam_skip_helper_is_noop_without_hermetic_flag(monkeypatch):
    """Without the flag the default stays fail-closed: no silent skip."""
    monkeypatch.delenv(HERMETIC_ENV_FLAG, raising=False)
    monkeypatch.setattr(
        "tests.conftest.live_collector_pids", lambda: [FAKE_COLLECTOR_PID]
    )
    skip_if_live_collector_present("must not skip")  # no exception


def test_seam_skip_helper_is_noop_without_live_collector(monkeypatch):
    monkeypatch.setenv(HERMETIC_ENV_FLAG, "1")
    monkeypatch.setattr("tests.conftest.live_collector_pids", lambda: [])
    skip_if_live_collector_present("must not skip")  # no exception


def test_seam_live_collector_pids_scans_proc(monkeypatch):
    """The detection seam is a real /proc scan (self excluded)."""
    monkeypatch.setattr(backfill_module.os, "getpid", lambda: 999999999)
    pids = backfill_module.live_collector_pids()
    assert 999999999 not in pids
    assert all(isinstance(pid, int) for pid in pids)


# ---------------------------------------------------------------------------
# Backfill paths (collector-dependent precondition -> explicit skip).
# ---------------------------------------------------------------------------


def test_history_fetch_builds_bars(tmp_path, monkeypatch):
    # Hermetic: the guard's other-process detection is pinned, so this test
    # does not depend on the host's process table (the live collector daemon
    # runs here). No skip needed — the precondition is established locally.
    monkeypatch.setattr(backfill_module, "live_collector_pids", lambda: [])

    def fetch(symbol, start, end):
        assert symbol == "EUR/USD"
        return _ticks(start)

    bf = HistoricalDataBackfill(history_fetch=fetch, data_dir=str(tmp_path))
    df = bf.backfill_symbol(
        "EUR/USD", "H1", start_date="2026-11-11T00:00:00+00:00",
        end_date="2026-11-11T06:00:00+00:00",
    )
    assert not df.empty
    assert list(df.columns) == ["timestamp", "open", "high", "low", "close", "volume"]
    assert (df["high"] >= df["low"]).all()
    assert len(df) == 3  # 180 minutes of ticks -> three H1 bars


def test_no_transport_falls_back_to_csv(tmp_path, monkeypatch):
    monkeypatch.setenv("AYUMI_COLLECTOR", "0")
    monkeypatch.setattr(backfill_module, "live_collector_pids", lambda: [])
    csv = tmp_path / "EURUSD_H1.csv"
    csv.write_text("Date,Open,High,Low,Close,Volume\n")
    bf = HistoricalDataBackfill(history_fetch=None, data_dir=str(tmp_path))
    df = bf.backfill_symbol("EUR/USD", "H1")
    assert df.empty  # empty CSV -> empty frame, no connection attempt


def test_transport_error_degrades_to_csv(tmp_path, monkeypatch):
    monkeypatch.setattr(backfill_module, "live_collector_pids", lambda: [])

    def boom(symbol, start, end):
        raise RuntimeError("transport down")

    csv = tmp_path / "EURUSD_H1.csv"
    csv.write_text("Date,Open,High,Low,Close,Volume\n")
    bf = HistoricalDataBackfill(history_fetch=boom, data_dir=str(tmp_path))
    df = bf.backfill_symbol("EUR/USD", "H1")
    assert df.empty
