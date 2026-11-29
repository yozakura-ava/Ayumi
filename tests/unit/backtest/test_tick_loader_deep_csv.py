"""Card 388acc2e: tick_loader CSV resolution must find deep ``_full.csv`` exports.

The blend WF runner (``scripts/run_blend_walkforward_for_dsr.py``) loads bars
via ``backtest.tick_loader.load_bars``.  The CSV fallback previously built only
``<SYM>_<TF>.csv`` and errored for the deep exports that ship
``EURUSD_M15_full.csv`` under ``data/exports/market_bars_deep/``.  The resolver
must prefer a ``_full`` file when present and fall back to the legacy shallow
name, without renaming any data file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import backtest.tick_loader as tick_loader

# CI order-dependence (card 36c4ef2d): in the full ``pytest tests/unit`` run,
# tests/conftest.py's stub-isolation hook permanently evicts the real
# ``backtest.*`` modules when a stub-installing module (e.g.
# ctrader/test_forward_test_flag_persistence.py) is collected after an earlier
# module imported them. A collection-time-bound ``_resolve_csv_path`` would
# then be a STALE function object whose globals monkeypatch never touches (the
# patch lands on the freshly re-imported module), so the resolver returns
# real-repo paths. Access everything through the module attribute so the
# callable and the patched globals are always the live module instance.


class TestResolveCsvPath:
    def test_deep_full_export_preferred(self, tmp_path: Path, monkeypatch):
        """A deep ``<SYM>_<TF>_full.csv`` wins over the legacy shallow file."""
        deep = tmp_path / "deep"
        hist = tmp_path / "hist"
        deep.mkdir()
        hist.mkdir()
        monkeypatch.setattr(tick_loader, "_DEEP_EXPORT_DIR", deep)
        monkeypatch.setattr(tick_loader, "_CSV_DIR", hist)
        (deep / "EURUSD_M15_full.csv").write_text("timestamp,open,high,low,close\n")
        (hist / "EURUSD_M15.csv").write_text("timestamp,open,high,low,close\n")

        resolved = tick_loader._resolve_csv_path("EURUSD", "M15")
        assert resolved == deep / "EURUSD_M15_full.csv"

    def test_historical_full_fallback(self, tmp_path: Path, monkeypatch):
        """``_full`` in the legacy historical dir is preferred over shallow."""
        deep = tmp_path / "deep"
        hist = tmp_path / "hist"
        hist.mkdir()
        monkeypatch.setattr(tick_loader, "_DEEP_EXPORT_DIR", deep)
        monkeypatch.setattr(tick_loader, "_CSV_DIR", hist)
        (hist / "EURUSD_M15_full.csv").write_text("timestamp,open,high,low,close\n")
        (hist / "EURUSD_M15.csv").write_text("timestamp,open,high,low,close\n")

        resolved = tick_loader._resolve_csv_path("EURUSD", "M15")
        assert resolved == hist / "EURUSD_M15_full.csv"

    def test_legacy_shallow_still_resolves(self, tmp_path: Path, monkeypatch):
        """No ``_full`` anywhere -> legacy ``<SYM>_<TF>.csv`` still loads."""
        deep = tmp_path / "deep"
        hist = tmp_path / "hist"
        hist.mkdir()
        monkeypatch.setattr(tick_loader, "_DEEP_EXPORT_DIR", deep)
        monkeypatch.setattr(tick_loader, "_CSV_DIR", hist)
        (hist / "GBPUSD_H1.csv").write_text("timestamp,open,high,low,close\n")

        assert tick_loader._resolve_csv_path("GBPUSD", "H1") == hist / "GBPUSD_H1.csv"

    def test_missing_returns_none(self, tmp_path: Path, monkeypatch):
        deep = tmp_path / "deep"
        hist = tmp_path / "hist"
        hist.mkdir()
        monkeypatch.setattr(tick_loader, "_DEEP_EXPORT_DIR", deep)
        monkeypatch.setattr(tick_loader, "_CSV_DIR", hist)

        assert tick_loader._resolve_csv_path("USDJPY", "M15") is None

    def test_live_repos_deep_eurusd_m15_resolves(self):
        """In the real repo tree, EURUSD/M15 resolves to the deep export."""
        if not (tick_loader._DEEP_EXPORT_DIR / "EURUSD_M15_full.csv").is_file():
            pytest.skip("deep export data/exports/market_bars_deep not present")
        resolved = tick_loader._resolve_csv_path("EURUSD", "M15")
        assert resolved is not None
        assert resolved.name == "EURUSD_M15_full.csv"
        assert resolved == tick_loader._DEEP_EXPORT_DIR / "EURUSD_M15_full.csv"
        assert resolved.is_file()
