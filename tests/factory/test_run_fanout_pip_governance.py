"""Fanout-layer pip governance + TF-proxy marker tests (DEBT-2b, card 88500b38).

Adapts the planted-mismatch pattern from tests/hopper/test_fx_symbol_threading.py
(runner-side cross_check_stats_pip, DEBT-2a) to scripts/factory/run_fanout.py:
the canonical pip map must GOVERN inside the fanout, the spread-stats table's
pip_size must only cross-check (fail-loud on contradiction), and TF-proxy
distributions must carry the proxied_from marker into the effective spread.

Hermeticity (card 88500b38 finding): run_fanout's import surface extends
beyond committed main — forex_bot/factory/{hygiene_triage,templates/catalog,
templates/catalog_wave5,templates/indicators}.py and backtest fill_model.py
are UNTRACKED in the live tree, and confidence/gates.py carries an
uncommitted PROVISIONAL_SYMBOL_TF_SPREADS. Minimal stubs are installed only
when the real module/attribute is absent, so this suite passes on a clean
checkout. None of the stubbed surface is exercised by spread_for_tf —
the function under test binds only pip_value_for_symbol and the gates floor.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import sys
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "factory" / "run_fanout.py"


def _ensure_module(fullname: str, **attrs):
    """Import a real module when present; otherwise install a minimal stub.

    Parent packages stay real; only the leaf module is synthesized, and only
    on a clean checkout (the live tree provides the real lab modules).
    """
    try:
        return importlib.import_module(fullname)
    except ModuleNotFoundError:
        pass
    parent_name, _, leaf = fullname.rpartition(".")
    parent = importlib.import_module(parent_name) if parent_name else None
    mod = types.ModuleType(fullname)
    mod._tsukasa_stub = True  # conftest _remove_backtest_stubs marker
    for key, value in attrs.items():
        setattr(mod, key, value)
    sys.modules[fullname] = mod
    if parent is not None and not hasattr(parent, leaf):
        setattr(parent, leaf, mod)
    return mod


def _ensure_attr(module_name: str, attr: str, value):
    """Set a fallback attribute on a real module when the live-tree edit
    that introduces it is not committed (no-op when the real attr exists)."""
    mod = importlib.import_module(module_name)
    if not hasattr(mod, attr):
        setattr(mod, attr, value)
    return mod


class _ConfidenceEngineStub:  # pragma: no cover - structural stub only
    def __init__(self, *args, **kwargs):
        self.gate_config = kwargs.get("gate_config")

    def score(self, *args, **kwargs):  # pragma: no cover - unused here
        raise NotImplementedError("stub")


_ensure_module(
    "backtest.fill_model",
    SlippageConfig=type("SlippageConfig", (), {"__init__": lambda self: None}),
)
_ensure_attr("confidence.gates", "PROVISIONAL_SYMBOL_TF_SPREADS", {})
try:
    _ensure_attr("confidence.engine", "ConfidenceEngine", _ConfidenceEngineStub)
except ModuleNotFoundError:
    pass
_ensure_attr(
    "quant.walk_forward",
    "_trades_per_year_from_bars",
    lambda bars, n_trades: None,
)
_ensure_module("forex_bot.factory.hygiene_triage", ENGINE_ARTIFACT_ABS_SR=100.0)
_ensure_module(
    "forex_bot.factory.templates.catalog",
    ADMISSION_MIN_BARS={},
    FAMILY_GRIDS={},
)
_ensure_module("forex_bot.factory.templates.catalog_wave5", FAMILY_GRIDS_WAVE5={})
_ensure_module(
    "forex_bot.factory.templates.indicators",
    FEATURE_KEYS=(),
    compute_feature_vector=lambda *a, **k: {},
    infer_tf_minutes=lambda *a, **k: 15,
)


def _load_fanout():
    spec = importlib.util.spec_from_file_location("run_fanout_debt2b", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("run_fanout_debt2b", mod)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def fanout():
    return _load_fanout()


def _stats(symbol: str, pip_size, tfs=("M15",)) -> dict:
    per_tf = {tf: {"spread_pips": {"p90": 1.2}, "n": 42} for tf in tfs}
    stats: dict = {"schema": "1", "symbol": symbol, "per_timeframe": per_tf}
    if pip_size is not None:
        stats["pip_size"] = pip_size
    return stats


def test_canonical_governs_consistent_stats_pass(fanout, monkeypatch):
    monkeypatch.setattr(fanout, "SYMBOL", "EURUSD")
    info = fanout.spread_for_tf(_stats("EURUSD", 0.0001), "M15")
    assert info["pip_size"] == pytest.approx(0.0001)


def test_planted_stats_mismatch_is_loud(fanout, monkeypatch):
    monkeypatch.setattr(fanout, "SYMBOL", "EURUSD")
    with pytest.raises(SystemExit, match="contradicts canonical"):
        fanout.spread_for_tf(_stats("EURUSD", 0.1), "M15")  # XAUUSD pip planted


def test_missing_stats_pip_size_defers_to_canonical(fanout, monkeypatch):
    monkeypatch.setattr(fanout, "SYMBOL", "EURUSD")
    info = fanout.spread_for_tf(_stats("EURUSD", None), "M15")
    assert info["pip_size"] == pytest.approx(0.0001)


def test_stats_symbol_mismatch_still_loud(fanout, monkeypatch):
    monkeypatch.setattr(fanout, "SYMBOL", "EURUSD")
    with pytest.raises(SystemExit, match="!= --symbol"):
        fanout.spread_for_tf(_stats("XAUUSD", 0.0001), "M15")


def test_proxied_from_marker_when_tf_missing(fanout, monkeypatch):
    monkeypatch.setattr(fanout, "SYMBOL", "XAUUSD")
    info = fanout.spread_for_tf(_stats("XAUUSD", 0.1, tfs=("M15",)), "M5")
    assert info["proxied_from"] == "M15"
    assert info["pip_size"] == pytest.approx(0.1)


def test_proxied_from_none_when_tf_present(fanout, monkeypatch):
    monkeypatch.setattr(fanout, "SYMBOL", "XAUUSD")
    info = fanout.spread_for_tf(_stats("XAUUSD", 0.1, tfs=("M15",)), "M15")
    assert info["proxied_from"] is None


def test_governance_resolves_through_canonical_module(fanout):
    # DEBT-2a contract: the canonical map is resolved through the existing
    # forex_bot.utils.pip_value module, never a local duplicate map inside
    # the fanout script.
    src = inspect.getsource(fanout)
    assert "pip_value_for_symbol" in src
    assert "SYMBOL_PIP_SIZE" not in src
