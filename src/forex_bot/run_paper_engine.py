"""Wave-5 cTrader DEMO paper runner — real execution on the demo account.

Owner directive (2026-11-02): "paper staging" means actual order
execution on cTrader DEMO (demo.ctraderapi.com), not local PaperTrader
bookkeeping.  This runner wires the staged FTMO qualifiers to the
existing ForwardTestEngine live path, which fails closed against any
live endpoint: the Open API host is pinned to ``demo.ctraderapi.com``
and every credential comes from the repo ``.env`` demo account.

Executed set:
  * config/paper_ftmo_1step.yaml        — 6 killzone-mom M15 (enabled by
    Ava per owner authorization 2026-11-02);
  * config/paper_ftmo_1step_wave5.yaml  — wave-5 confluence qualifiers
    (enabled flags honored as-is; ships disabled).

Usage:
  PYTHONPATH=src/forex_bot:src python -m run_wave5_paper_demo
  PYTHONPATH=src/forex_bot:src python -m run_wave5_paper_demo --dry-run
"""

from __future__ import annotations

import logging
import signal as sig
import sys
import threading
from pathlib import Path

try:
    from dotenv import load_dotenv

    _env_path = Path(__file__).resolve().parents[2] / ".env"
    load_dotenv(_env_path)
except ImportError:
    pass

# Package-style invocation shim (card b7c57464): the hopper runner launches this
# module as `python -m forex_bot.run_wave5_paper_demo` with PYTHONPATH=<repo>/src,
# under which repo-local top-level packages (`adapters`, `strategies`) are NOT
# importable — the documented invocation is PYTHONPATH=src/forex_bot:src. Insert
# this file's directory into sys.path so BOTH invocation styles resolve the
# import chain. A long-lived runner process re-reads this file on every stage
# spawn, so this fix takes effect without restarting the runner.
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from adapters.ctrader.credentials import CredentialError, CredentialManager
from adapters.ctrader.forward_test_engine import ForwardTestConfig, ForwardTestEngine
from adapters.ctrader.risk_guard import FTMOConfig
from strategies.killzone_momentum import KillzoneMomentumConfig, KillzoneMomentumStrategy

logger = logging.getLogger("run_wave5_paper_demo")

REPO = Path(__file__).resolve().parents[2]

# RULE #2 (card a5f8db22): credentials come from the canonical
# data/.credentials store — never os.environ. Same four-key requirement as
# the pre-RULE-#2 env gate; exit 2 fail-closed semantics preserved.
_REQUIRED_CREDENTIAL_FIELDS = ("client_id", "client_secret", "access_token", "account_id")
CONFIGS = [
    REPO / "config" / "paper_ftmo_1step.yaml",
    REPO / "config" / "paper_ftmo_1step_wave5.yaml",
]
SYMBOL = "XAUUSD"
BAR_PERIOD_MINUTES = 15
DEMO_HOST = "demo.ctraderapi.com"

# kz-trend family (card 1225a417): EURUSD M5 qualifiers staged in the
# 2026-11-03 bqes2 fanout; dedicated engine group so per-symbol bars are
# never cross-fed between families (the engine routes by symbol, not by
# strategy, so a shared engine would evaluate killzone-mom on EURUSD bars).
KZ_SEED_DIR = REPO / "data" / "bqes2" / "2026-11-03-220211-fx-eurusd-kz-seed20261103b"
KZ_CONFIG = REPO / "config" / "paper_ftmo_fx-eurusd-kz-seed20261103b.yaml"
KZ_SYMBOL = "EURUSD"
KZ_BAR_PERIOD_MINUTES = 5
KZ_LOG_DIR = "logs/wave5_demo_paper_kztrend"


def _parse_killzone_id(candidate_id: str) -> KillzoneMomentumConfig | None:
    """killzone-mom-m15-lbl12-srng8 -> tuned config (M15 preset)."""
    # killzone-mom-m15-lbl12-srng15
    parts = candidate_id.split("-")
    if len(parts) != 5 or parts[0] != "killzone" or parts[1] != "mom":
        return None
    lbl = int(parts[3].removeprefix("lbl"))
    srng = float(parts[4].removeprefix("srng"))
    return KillzoneMomentumConfig(
        symbol=SYMBOL,
        breakout_lookback_bars=lbl,
        min_session_range_pips=srng,
    )


class _NamedStrategy:
    """Identity wrapper: KillzoneMomentumStrategy.name is a read-only
    property, but the engine keys strategy_timeframes/stats on ``name`` —
    each staged candidate needs a unique label."""

    def __init__(self, inner, name: str) -> None:
        self._inner = inner
        self.name = name

    def evaluate(self, state):
        return self._inner.evaluate(state)


def _enabled_candidates() -> list[dict]:
    """Read enabled strategies from the staged paper configs."""
    import yaml

    out: list[dict] = []
    for path in CONFIGS:
        if not path.exists():
            logger.warning("config missing, skipping: %s", path)
            continue
        cfg = yaml.safe_load(path.read_text())
        for cid, row in (cfg.get("strategies") or {}).items():
            if row.get("enabled"):
                out.append({"candidate_id": cid, "config_path": path, **row})
    return out


def _build_strategies() -> list:
    """Instantiate one live-engine strategy per ENABLED staged candidate.

    All staged candidates are M15 XAUUSD.  killzone-mom maps to the live
    KillzoneMomentumStrategy with its grid params; wave-5 confluence
    candidates map to the factory-side confluence strategies (same
    evaluate(state)->signal duck-type the engine consumes).
    """
    sys.path.insert(0, str(REPO / "src"))
    from forex_bot.factory.templates.strategies_confluence import (
        DonchianRsiRegimeStrategy,
        KillzoneAdxConfluenceStrategy,
        SqueezeVolumeConfluenceStrategy,
    )
    from forex_bot.factory.templates.strategies_v2 import V2Config

    strategies: list = []
    seen_names: set[str] = set()
    for row in _enabled_candidates():
        cid = row["candidate_id"]
        if cid.startswith("killzone-mom-"):
            kcfg = _parse_killzone_id(cid)
            if kcfg is None:
                logger.error("unparseable killzone id %s — SKIPPED", cid)
                continue
            strat = KillzoneMomentumStrategy(kcfg)
        elif cid.startswith("kz-adx-"):
            thr = float(cid.rsplit("adx", 1)[-1])
            strat = KillzoneAdxConfluenceStrategy(V2Config(symbol=SYMBOL), adx_threshold=thr)
        elif cid.startswith("dc-rsi-"):
            period = int(cid.rsplit("dc", 1)[-1])
            strat = DonchianRsiRegimeStrategy(V2Config(symbol=SYMBOL), donchian_period=period)
        elif cid.startswith("sq-vol-"):
            floor = float(cid.rsplit("mfl", 1)[-1])
            strat = SqueezeVolumeConfluenceStrategy(
                V2Config(symbol=SYMBOL), mfi_floor=floor
            )
        else:
            logger.error("unknown staged family for %s — SKIPPED", cid)
            continue
        label = f"{cid} [demo-paper]"
        if label in seen_names:
            continue
        seen_names.add(label)
        strategies.append(_NamedStrategy(strat, label))
        logger.info("staged: %s", label)
    return strategies


def _parse_kztrend_id(candidate_id: str):
    """kz-trend-m5-kzb20261103b-100 -> factory TrendAlignedKillzoneStrategy.

    Mirrors the fanout-side kz-trend builder exactly: params + geometry come
    from the candidate artifact json in the bqes2 out_dir candidates/ dir
    (htf_ema_period from params, breakout/SL geometry from geometry).
    """
    from forex_bot.factory.templates.strategies_v2 import (
        TrendAlignedKillzoneStrategy,
        V2Config,
    )

    parts = candidate_id.split("-")
    if parts[:2] != ["kz", "trend"]:
        return None
    import json

    cpath = KZ_SEED_DIR / "candidates" / f"{candidate_id}.json"
    if not cpath.exists():
        logger.error("kz-trend candidate artifact missing: %s", cpath)
        return None
    cand = json.loads(cpath.read_text())
    geom = cand.get("geometry") or {}
    params = cand.get("params") or {}
    v2cfg = V2Config(
        symbol=KZ_SYMBOL,
        sl_atr_multiplier=float(geom.get("sl_atr_multiplier", 1.5)),
        hard_cap_sl_pips=float(geom.get("hard_cap_sl_pips", 30.0)),
        min_sl_pips=float(geom.get("min_sl_pips", 10.0)),
    )
    return TrendAlignedKillzoneStrategy(
        v2cfg,
        htf_ema_period=int(params.get("htf_ema_period", 50)),
        breakout_lookback=int(geom.get("breakout_lookback_bars", 8)),
    )


def _build_kztrend_strategies(config_path: Path) -> list:
    """One live-engine strategy per ENABLED kz-trend candidate (EURUSD M5)."""
    import yaml

    from forex_bot.factory.templates.strategies_v2 import (
        TrendAlignedKillzoneStrategy,
    )

    if not config_path.exists():
        logger.warning("kz config missing, skipping: %s", config_path)
        return []
    cfg = yaml.safe_load(config_path.read_text())
    strategies: list = []
    seen: set[str] = set()
    for cid, row in (cfg.get("strategies") or {}).items():
        if not row.get("enabled"):
            continue
        strat = _parse_kztrend_id(cid)
        if strat is None:
            logger.error("unparseable kz-trend id %s — SKIPPED", cid)
            continue
        label = f"{cid} [demo-paper]"
        if label in seen:
            continue
        seen.add(label)
        strategies.append(_NamedStrategy(strat, label))
        logger.info("staged kz-trend: %s", label)
    return strategies


def _ftmo_from_yaml(path: Path) -> "FTMOConfig":
    """FTMO caps from the staged config risk section (defaults = 1-Step)."""
    import yaml

    cfg = yaml.safe_load(path.read_text()) or {}
    risk = cfg.get("risk") or {}
    return FTMOConfig(
        daily_loss_limit_pct=float(risk.get("daily_loss_limit_pct", 0.03)),
        total_drawdown_limit_pct=float(risk.get("max_drawdown_pct", 0.10)),
        max_trades_per_day=int(risk.get("max_trades_per_day", 4)),
        max_positions=int(risk.get("max_concurrent_positions", 2)),
        min_risk_reward=0.0,
    )


def _make_engine(strategies, symbol, bar_minutes, log_dir, ftmo=None):
    config = ForwardTestConfig(
        symbol=symbol,
        starting_balance=10_000.0,  # FTMO 1-Step baseline
        min_confidence=0.50,
        bar_period_minutes=bar_minutes,
        min_bars_for_evaluation=50,
        max_bars_per_symbol=500,
        live_mode=True,  # DEMO execution via demo.ctraderapi.com
        openapi_host=DEMO_HOST,
        openapi_port=5035,
        log_dir=log_dir,
        health_monitor_interval_sec=5.0,
        max_reconnect_attempts=20,
        reset_on_start=False,
    )
    if ftmo is None:
        ftmo = FTMOConfig(
            daily_loss_limit_pct=0.03,
            total_drawdown_limit_pct=0.10,
            max_trades_per_day=4,
            max_positions=2,
            min_risk_reward=0.0,
        )
    return ForwardTestEngine(config=config, strategies=strategies, ftmo_config=ftmo)



def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    dry_run = bool(argv and "--dry-run" in argv)

    cred_mgr = CredentialManager(
        credentials_path=REPO / "data" / ".credentials",
        env_path=REPO / ".env",
    )
    legacy_keys = cred_mgr.legacy_env_keys()
    if legacy_keys:
        print(
            "FATAL: legacy CTRADER_* entries in .env (" + ", ".join(legacy_keys) + ") — "
            "data/.credentials is the single credential source (RULE #2, card a5f8db22); "
            "demo path fails closed",
            flush=True,
        )
        return 2
    try:
        creds = cred_mgr.load()
    except CredentialError as exc:
        print(f"FATAL: canonical credential store unavailable: {exc} — demo path fails closed", flush=True)
        return 2
    missing = [f for f in _REQUIRED_CREDENTIAL_FIELDS if not str(creds.get(f, "") or "").strip()]
    if missing:
        print(
            "FATAL: canonical credential store missing fields (" + ", ".join(missing) + ") — "
            "demo path fails closed",
            flush=True,
        )
        return 2

    strategies = _build_strategies()
    kz_strategies = _build_kztrend_strategies(KZ_CONFIG)
    if not strategies and not kz_strategies:
        # Either group may be paused (single cTrader session per account);
        # only bail when BOTH are empty.
        print("FATAL: no enabled staged candidates", flush=True)
        return 2

    engines = []
    if strategies:
        engines.append(_make_engine(strategies, SYMBOL, BAR_PERIOD_MINUTES,
                                    "logs/wave5_demo_paper"))
    if kz_strategies:
        engines.append(_make_engine(kz_strategies, KZ_SYMBOL, KZ_BAR_PERIOD_MINUTES,
                                    KZ_LOG_DIR, ftmo=_ftmo_from_yaml(KZ_CONFIG)))
    if not engines:
        print("FATAL: no engine groups wired", flush=True)
        return 2

    if dry_run:
        print(f"DRY-RUN OK: {len(engines)} engine group(s) for DEMO ({DEMO_HOST}):")
        print(f"  XAUUSD M15: {[s.name for s in strategies]}")
        print(f"  EURUSD M5:  {[s.name for s in kz_strategies]}")
        return 0

    stop = threading.Event()

    def _sigint(_a, _b):
        stop.set()

    sig.signal(sig.SIGINT, _sigint)
    sig.signal(sig.SIGTERM, _sigint)

    for engine in engines:
        if not engine.start():
            print(f"FATAL: engine group failed to start: "
                  f"{[s.name for s in engine._strategies]}", flush=True)
            for e in engines:
                e.stop()
            return 2
    logger.info("wave-5 DEMO paper engine running: %d engine group(s), host=%s",
                len(engines), DEMO_HOST)
    try:
        while not stop.is_set():
            stop.wait(30)
    finally:
        for engine in engines:
            engine.stop()
        logger.info("engines stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
