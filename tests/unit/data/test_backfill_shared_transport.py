"""Card b9da7de3: legacy backfill uses only the injected shared transport.

Scoped tests (HR5): the legacy HistoricalDataBackfill must never construct a
private cTrader client, must aggregate bars from the collector's
history_fetch contract, and must refuse to run alongside a live collector.
"""

import importlib.util
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from data.backfill import (
    CollectorLiveError,
    HistoricalDataBackfill,
    ensure_no_live_collector,
)

NOW = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)


def _ticks(start, hours=3, per_hour=60):
    rows = []
    for i in range(hours * per_hour):
        ts = start + pd.Timedelta(minutes=i)
        rows.append({"ts": ts.isoformat(), "bid": 1.0, "ask": 1.0002})
    return rows


def test_no_private_ctrader_client_import():
    spec = importlib.util.find_spec("data.backfill")
    src = open(spec.origin).read()
    assert "CTraderOpenApiClient" not in src
    assert "cTraderCredentials" not in src
    assert "calculate_chunks" not in src


def test_guard_refuses_in_process_collector(monkeypatch):
    monkeypatch.setenv("AYUMI_COLLECTOR", "1")
    with pytest.raises(CollectorLiveError):
        ensure_no_live_collector()


def test_guard_allows_no_collector(monkeypatch):
    monkeypatch.setenv("AYUMI_COLLECTOR", "0")
    ensure_no_live_collector()  # must not raise


def test_history_fetch_builds_bars(tmp_path):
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
    csv = tmp_path / "EURUSD_H1.csv"
    csv.write_text("Date,Open,High,Low,Close,Volume\n")
    bf = HistoricalDataBackfill(history_fetch=None, data_dir=str(tmp_path))
    df = bf.backfill_symbol("EUR/USD", "H1")
    assert df.empty  # empty CSV -> empty frame, no connection attempt


def test_transport_error_degrades_to_csv(tmp_path):
    def boom(symbol, start, end):
        raise RuntimeError("transport down")

    csv = tmp_path / "EURUSD_H1.csv"
    csv.write_text("Date,Open,High,Low,Close,Volume\n")
    bf = HistoricalDataBackfill(history_fetch=boom, data_dir=str(tmp_path))
    df = bf.backfill_symbol("EUR/USD", "H1")
    assert df.empty
