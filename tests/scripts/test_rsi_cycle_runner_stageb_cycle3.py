"""Cycle-3 scoped tests (card 061d9661): session wiring + LBO family onboard.

Scoped per HR5: exercises only the changed surface of
scripts/rsi_cycle_runner_stageb.py - config_class dispatch, FAMILIES
integrity, and session-aware MarketState construction in walk_signals.
"""
import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))


def _load_runner():
    spec = importlib.util.spec_from_file_location(
        "stageb_runner", REPO / "scripts" / "rsi_cycle_runner_stageb.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cycle_id_is_003():
    R = _load_runner()
    # The runner exposes the cycle id as CYCLE_ID_DEFAULT (the CLI/env
    # precedence chain --cycle-id > RSI_CYCLE_ID > default -- lives in
    # R._resolve_cycle_id); the legacy bare CYCLE_ID attribute is gone.
    assert R.CYCLE_ID_DEFAULT == "rsi-stage-b-cycle-003"


def test_lbo_family_registered_with_config_class():
    from forex_bot.strategies.london_breakout_retest import LondonBreakoutConfig
    R = _load_runner()
    assert "lbo" in R.FAMILIES
    spec = R.FAMILIES["lbo"]
    assert spec["class"] == "LondonBreakoutRetestStrategy"
    assert spec["config_class"] == "LondonBreakoutConfig"
    valid = set(LondonBreakoutConfig.__dataclass_fields__)
    for p in spec["proposals"]:
        assert set(p["diff"]) <= valid


def test_config_class_dispatch_applies_diff():
    import importlib as _il
    from forex_bot.strategies.london_breakout_retest import (
        LondonBreakoutConfig, LondonBreakoutRetestStrategy)
    R = _load_runner()
    spec = R.FAMILIES["lbo"]
    cfg_cls = getattr(_il.import_module(spec["config_module"]), spec["config_class"])
    cfg = cfg_cls(**{"min_asian_range_pips": 15.0})
    strat = LondonBreakoutRetestStrategy(config=cfg)
    assert strat.config.min_asian_range_pips == 15.0
    assert LondonBreakoutConfig().min_asian_range_pips == 8.0


def _init_csv_market_source(R):
    """Init the module-level market source from the FROZEN repo-tracked deep
    CSV (no live DB, no engine process). The runner's live-DB resolution is
    AYUMI_MARKET_DB -> repo-local data/ayumi_market.duckdb (card 9ba42092);
    this scoped test deliberately uses the deterministic git-tracked CSV
    export instead so it never touches the live market database."""
    market = R.MarketBars(
        symbol="XAUUSD", source="csv",
        csv_root=REPO / "data" / "exports" / "market_bars_deep",
        csv_justification="cycle-3 scoped test: frozen repo-tracked deep CSV")
    R.init_market_source(market)
    return market


def test_walk_signals_is_session_aware():
    """kz-adx must emit signals when session wiring is live; in cycle-2
    (no current_session) the same walk emitted exactly zero."""
    R = _load_runner()
    _init_csv_market_source(R)
    bars, _ = R.load_bars("M15", *R.WINDOWS["IS"], 3000)
    assert bars, "no bars loaded"
    sigs, meta = R.walk_signals("kz-adx", "baseline", {}, bars)
    assert len(sigs) > 0, "session-wired kz-adx emitted zero signals"


def test_walk_signals_lbo_config_class():
    R = _load_runner()
    _init_csv_market_source(R)
    bars, _ = R.load_bars("M15", *R.WINDOWS["IS"], 8000)
    sigs, meta = R.walk_signals("lbo", "baseline", {}, bars)
    assert "walk_seconds" in meta
