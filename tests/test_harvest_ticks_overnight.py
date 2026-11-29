"""Unit tests for scripts/harvest_ticks_overnight.py fixes (card e0003f7b).

Covers the three 2026-11-21 fixes:
- OUTPUT_DIR resolves $AYUMI_ROOT from env (was a literal "$AYUMI_ROOT" path)
- price_scale(): metals 1e3, FX majors 1e5 (was flat 1e6)
- Dukascopy URL month segment is 0-indexed
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "harvest_ticks_overnight.py"


def _load_module(monkeypatch, tmp_path, ayumi_root=None):
    if ayumi_root is not None:
        monkeypatch.setenv("AYUMI_ROOT", str(ayumi_root))
    else:
        monkeypatch.delenv("AYUMI_ROOT", raising=False)
    spec = importlib.util.spec_from_file_location("harvest_ticks_overnight_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_output_dir_resolves_env(monkeypatch, tmp_path):
    mod = _load_module(monkeypatch, tmp_path, ayumi_root=tmp_path)
    assert mod.OUTPUT_DIR == tmp_path / "tools" / "dukascopy-harvester" / "output"
    # the bug: a literal '$AYUMI_ROOT' path component
    assert "$AYUMI_ROOT" not in str(mod.OUTPUT_DIR)


def test_output_dir_falls_back_to_repo_root(monkeypatch, tmp_path):
    mod = _load_module(monkeypatch, tmp_path)
    assert mod.OUTPUT_DIR == REPO_ROOT / "tools" / "dukascopy-harvester" / "output"


def test_price_scale_metals_vs_fx():
    assert import_price_scale()("XAUUSD") == 1_000.0
    assert import_price_scale()("xagusd") == 1_000.0
    assert import_price_scale()("EURUSD") == 100_000.0
    assert import_price_scale()("USDJPY") == 100_000.0


def import_price_scale():
    # module-level constant import without env games (price_scale is pure)
    spec = importlib.util.spec_from_file_location("harvest_ticks_overnight_ps", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.price_scale


def test_url_month_is_zero_indexed(monkeypatch, tmp_path):
    """fetch_hour_ticks must request month-1 (Dukascopy 0-indexed months)."""
    mod = _load_module(monkeypatch, tmp_path)
    seen = {}

    def fake_fetch(url):
        seen["url"] = url
        return None  # None return avoids decode path

    monkeypatch.setattr(mod, "fetch_url", fake_fetch)
    import datetime as dt

    mod.fetch_hour_ticks("XAUUSD", dt.date(2024, 9, 9), 2)
    assert "/2024/08/09/02h_ticks.bi5" in seen["url"], seen["url"]
