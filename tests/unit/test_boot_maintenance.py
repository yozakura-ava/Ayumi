"""Card 8a13ef0c — env-gated boot maintenance hook.

Contract under test (storage.market_duckdb_writer._run_boot_maintenance):
- no work in the store  → ZERO borrows (drain and backfill both skipped);
- non-terminal gap rows → one fetch-backed drain through run_gap_drain;
- short crypto history  → per-symbol backfill with borrow+release pairing;
- any failure           → logged, never raised (live acquisition continues).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src" / "forex_bot"))

from storage import market_duckdb_writer as mdw  # noqa: E402

PENDING_ROW = {"symbol": "EURUSD", "timeframe": "M15", "status": "pending"}
DEPTH_OK_TS = 1_000_000  # ancient → 30-day depth reached
DEPTH_SHORT_TS = 9_999_999_999  # future-ish → depth missing


class FakeWriter:
    def __init__(self, gap_rows=None, ranges=None):
        self._gap_rows = gap_rows or []
        self._ranges = ranges or {}

    def gap_rows(self, statuses=("pending",)):
        return list(self._gap_rows)

    def bar_range(self, symbol, timeframe):
        return self._ranges.get((symbol, timeframe), (None, None))


class FakeCM:
    def __init__(self, fail_borrow=False):
        self.borrows: list[str] = []
        self.releases: list[str] = []
        self._fail = fail_borrow

    def borrow_market_client(self, borrower):
        if self._fail:
            raise RuntimeError("no engine-owned market session to borrow")
        self.borrows.append(borrower)
        return object()

    def release_market_borrow(self, borrower):
        self.releases.append(borrower)


@pytest.fixture
def collector_mocks(monkeypatch):
    import adapters.ctrader.collector as collector

    calls = {"drain": 0, "backfill": []}

    def fake_drain(writer, connection_manager=None, **_kw):
        calls["drain"] += 1
        return {"drained": 1, "rows": [{"x": 1}]}

    def fake_backfill(writer, market_client, symbol, timeframes=None,
                      lookback_days=None, **_kw):
        calls["backfill"].append(symbol)
        assert timeframes == ("M15", "M30", "H1")
        assert lookback_days == 30
        return {"symbol": symbol, "written": 7}

    monkeypatch.setattr(collector, "run_gap_drain", fake_drain)
    monkeypatch.setattr(collector, "backfill_symbol_history", fake_backfill)
    return calls


def test_no_work_zero_borrows(collector_mocks):
    writer = FakeWriter(
        gap_rows=[],
        ranges={("BTCUSD", "M15"): (DEPTH_OK_TS, DEPTH_OK_TS),
                ("ETHUSD", "M15"): (DEPTH_OK_TS, DEPTH_OK_TS)},
    )
    cm = FakeCM()
    mdw._run_boot_maintenance(writer, cm)
    assert collector_mocks == {"drain": 0, "backfill": []}
    assert cm.borrows == [] and cm.releases == []


def test_pending_rows_trigger_drain_only(collector_mocks):
    writer = FakeWriter(
        gap_rows=[PENDING_ROW],
        ranges={("BTCUSD", "M15"): (DEPTH_OK_TS, DEPTH_OK_TS),
                ("ETHUSD", "M15"): (DEPTH_OK_TS, DEPTH_OK_TS)},
    )
    cm = FakeCM()
    mdw._run_boot_maintenance(writer, cm)
    assert collector_mocks["drain"] == 1
    assert collector_mocks["backfill"] == []
    assert cm.borrows == []  # drain borrows internally via run_gap_drain


def test_short_crypto_history_backfills_with_borrow_pairing(collector_mocks):
    writer = FakeWriter(
        gap_rows=[],
        ranges={("BTCUSD", "M15"): (DEPTH_SHORT_TS, DEPTH_SHORT_TS),
                ("ETHUSD", "M15"): (None, None)},
    )
    cm = FakeCM()
    mdw._run_boot_maintenance(writer, cm)
    assert collector_mocks["drain"] == 0
    assert collector_mocks["backfill"] == ["BTCUSD", "ETHUSD"]
    assert cm.borrows == ["collector-history"] * 2
    assert cm.releases == ["collector-history"] * 2


def test_drain_failure_does_not_block_backfill(collector_mocks, monkeypatch):
    import adapters.ctrader.collector as collector

    def boom(*_a, **_kw):
        raise RuntimeError("borrow seam failed")

    monkeypatch.setattr(collector, "run_gap_drain", boom)
    writer = FakeWriter(
        gap_rows=[PENDING_ROW],
        ranges={("BTCUSD", "M15"): (DEPTH_SHORT_TS, DEPTH_SHORT_TS),
                ("ETHUSD", "M15"): (DEPTH_SHORT_TS, DEPTH_SHORT_TS)},
    )
    cm = FakeCM()
    mdw._run_boot_maintenance(writer, cm)  # must not raise
    assert collector_mocks["backfill"] == ["BTCUSD", "ETHUSD"]
    assert cm.releases == ["collector-history"] * 2


def test_borrow_failure_does_not_raise(collector_mocks):
    writer = FakeWriter(
        gap_rows=[],
        ranges={("BTCUSD", "M15"): (DEPTH_SHORT_TS, DEPTH_SHORT_TS),
                ("ETHUSD", "M15"): (DEPTH_SHORT_TS, DEPTH_SHORT_TS)},
    )
    cm = FakeCM(fail_borrow=True)
    mdw._run_boot_maintenance(writer, cm)  # must not raise
    assert collector_mocks["backfill"] == []


def test_env_gate_call_site():
    """The call site is armed only by AYUMI_BOOT_MAINTENANCE=1."""
    source = Path(mdw.__file__).read_text()
    assert 'os.getenv("AYUMI_BOOT_MAINTENANCE", "").strip() == "1"' in source
    # CB2 (card d7776922): run mode is a broker feed CLIENT — the gate is
    # still armed by the env flag, but the maintenance body is SKIPPED
    # LOUDLY (it borrowed the engine's direct session, which CB2 retires).
    assert 'AYUMI_BOOT_MAINTENANCE=1 ignored' in source
    assert "skipped LOUDLY" in source
