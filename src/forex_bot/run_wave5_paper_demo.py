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

Card 5f367c7c (C3 demo roster unit) entry extensions:
  * ``--config`` roster mode — the Wednesday demo roster config
    (config/engines/slot-a/demo-roster.yaml): multi-symbol M5 roster,
    auto-enable cap (owner ruling 2026-11-17T17:15Z), pid_guard session
    lock gating entry (ADR-1: one runner process per account).
  * ``--transport broker|direct|auto`` seam (RULE #1 re-scope): direct is
    the sanctioned exception ONLY until the CB1 cutover window; broker
    selection fails loud until the engine glue lands, and direct fails
    loud once the broker session is active — no silent fallback either way.
  * ``--legacy`` restores the exact pre-card staged-config behavior below.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import signal as sig
import sys
import threading
from pathlib import Path
from typing import Any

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
from adapters.ctrader.pid_guard import acquire_pid_lock
from adapters.ctrader.risk_guard import FTMOConfig
from strategies.killzone_momentum import KillzoneMomentumConfig, KillzoneMomentumStrategy
from ctrader_broker.config import SOCKET_ENV as BROKER_SOCKET_ENV
from ctrader_broker.config import default_socket_path

logger = logging.getLogger("run_wave5_paper_demo")


def attach_live_blend_runner(engine: ForwardTestEngine,
                             config: ForwardTestConfig,
                             ftmo: FTMOConfig | None) -> bool:
    """Construct + attach the BlendForwardTestRunner the engine's emission
    hooks expect on ``_blend_runner`` (card 79b6a92a).

    WITHOUT this attachment the entire B1a live-emission layer is
    architecturally dormant: every engine hook guards
    ``getattr(self, "_blend_runner", None)`` and no production code ever
    constructed the runner — fill rows, late-fill rows, and close rows all
    silently no-op'd in live while the env/dir appeared armed (the 18:45Z
    fill evidence). Absent env = previous behavior (no attachment); armed
    env = risk accounting + ``tft_trade_v1`` emission with the
    env-configured live dir. Attachment changes no trade decision — the
    engine's FTMO qualifiers govern execution; the runner adds sizer
    accounting, preflight reconcile, daily reset, and emission only.

    Returns True when the runner was constructed and attached.
    """
    live_dir = (os.environ.get("RSI_V2_LIVE_ARTIFACTS_DIR") or "").strip()
    account_id = None
    account_scope_key = None
    try:
        from forward_test.blend_runner import (
            account_scoped_live_dir,
            resolve_account_scope,
        )

        # Card 0d5597f6: the account this roster trades on — the roster
        # config's slot alias first (it resolves to the real id through the
        # gitignored local config), then the per-account unit's env value.
        # A candidate that cannot be resolved to a numeric id is skipped
        # (fail-closed — never a fabricated id, never the broker default).
        _candidates = [
            str(getattr(config, "account", "") or "").strip(),
            (os.environ.get("AYUMI_ROSTER_ACCOUNT") or "").strip(),
        ]
        for _candidate in _candidates:
            if not _candidate:
                continue
            _acc_id, _scope = resolve_account_scope(_candidate, REPO)
            if _acc_id:
                account_id, account_scope_key = _acc_id, _scope
                break
            if _scope and not account_scope_key:
                account_scope_key = _scope
        if not live_dir and account_scope_key:
            # Card 0d5597f6: the per-account unit did not pin a dir —
            # derive the account's OWN dir so live emission (ladder gate C
            # + tft_trade_v1 rows) stays active for this account instead
            # of going dormant, and two accounts never share one dir.
            live_dir = str(account_scoped_live_dir(account_scope_key))
        if account_scope_key and not account_id:
            # Fail-closed on the numeric id (never claim one we cannot
            # prove) but keep the rows attributable to the account slot.
            account_id = account_scope_key
    except Exception as exc:  # noqa: BLE001 — never into the trading path
        logger.error(
            "per-account live artifacts resolution failed (non-fatal): %r", exc,
        )
    if not live_dir:
        logger.warning(
            "RSI_V2_LIVE_ARTIFACTS_DIR unset and no account scope resolvable "
            "— B1a live emission stays DORMANT (no BlendForwardTestRunner "
            "attached; fill/close rows will not emit)")
        return False
    from forward_test.blend_runner import BlendForwardTestRunner

    live_root = Path(live_dir)
    blend_cfg = {
        "account_balance": float(config.starting_balance),
        "risk_per_trade_pct": 0.005,
        "daily_risk_cap_pct": (
            float(ftmo.daily_loss_limit_pct) if ftmo is not None else 0.03
        ),
        "spread_pips": {},
        "state_path": str(live_root / "risk_state.json"),
        "stats_log_path": str(live_root / "signal_stats.jsonl"),
        "rsi_v2_live_artifacts_dir": live_dir,
        "service_name": "wave5_live_roster",
    }
    if account_id:
        blend_cfg["account_id"] = account_id
    if account_scope_key:
        blend_cfg["account_scope_key"] = account_scope_key
    runner = BlendForwardTestRunner(config=blend_cfg)
    engine._blend_runner = runner
    logger.info(
        "B1a live emission ATTACHED: BlendForwardTestRunner dir=%s "
        "balance=%.2f daily_cap=%.4f account=%s", live_dir, blend_cfg["account_balance"],
        blend_cfg["daily_risk_cap_pct"], account_id or "unknown")
    return True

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
DEMO_PORT = 5035
DEFAULT_ROSTER_CONFIG = REPO / "config" / "engines" / "slot-a" / "demo-roster.yaml"
# Card 0b27abc1 r3: per-symbol lot sizes — wire volume = lots × lotSize
# (broker's ProtoOASymbolsListRes is the wire authority; this config is
# the engine-side mirror).
DEFAULT_SYMBOL_LOT_SIZES = (
    REPO / "config" / "engines" / "slot-a" / "symbol-lot-sizes.yaml"
)
DEMO_ROSTER_LOCK = "data/wave5_demo_paper.pid"  # --legacy mode only

# Card A1 (4aca247b): ADR-1 scoping — one runner process PER ACCOUNT, not
# per host. The roster lock path is derived from the config's account id
# (data/wave5_demo_paper_<account_id>.pid) so a second, different-account
# instance is no longer refused as a duplicate start; a SAME-account
# duplicate still is. Migration from the historical fixed
# data/wave5_demo_paper.pid: the running ACCT_SLOT_A unit keeps the old lock
# until its next restart, after which it holds the per-account path.
_ACCOUNT_LOCK_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _account_id_from_config(cfg: dict, repo_root: Path | None = None) -> str:
    """Extract + validate the roster config's account id (card A1).

    Card b3a20b79: tracked configs carry slot alias tokens
    (``ACCT_SLOT_A`` …); a token is resolved to the real account id via
    the gitignored ``config/engines/<slot>/account.local.yaml`` (see
    :mod:`forex_bot.slot_accounts`) — missing local config fails closed.

    Fail-closed (exit 2): a missing or unsafe id can never select a lock
    path — path traversal (``/``, ``..``, dots) is rejected outright so the
    derived pid-file name stays inside ``data/``.
    """
    from forex_bot.slot_accounts import resolve_account

    raw = str(cfg.get("account") or cfg.get("account_id") or "").strip()
    if not raw:
        _fatal("roster config has no account id — cannot derive per-account "
               "session lock (card A1 / ADR-1)")
    if not _ACCOUNT_LOCK_RE.fullmatch(raw):
        _fatal(f"roster config account id {raw!r} unsafe — per-account lock "
               "refused (only [A-Za-z0-9_-] allowed; no path traversal)")
    if raw.startswith("ACCT_SLOT_"):
        root = repo_root or REPO
        try:
            raw = resolve_account(root, raw)
        except (FileNotFoundError, ValueError) as exc:
            _fatal(f"slot alias resolution failed: {exc}")
        if not _ACCOUNT_LOCK_RE.fullmatch(raw):
            _fatal("resolved account id from local slot config is unsafe")
    return raw


def demo_roster_lock_path(root: Path, account_id: str) -> Path:
    """Per-account roster session lock (card A1, ADR-1: one runner per
    ACCOUNT). ``account_id`` must already be validated by
    :func:`_account_id_from_config` — validated again here so the path
    helper is safe standalone."""
    if not _ACCOUNT_LOCK_RE.fullmatch(str(account_id)):
        raise ValueError(f"unsafe account id for lock path: {account_id!r}")
    return root / "data" / f"wave5_demo_paper_{account_id}.pid"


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
    each staged candidate needs a unique label.

    Card b761beaf C3-2: also carries the strategy's DECLARED symbol list
    so cTraderLiveAdapter's strict pairing (AC3-1: strategies without
    declared symbols are never paired, fail-closed) can match each roster
    entry to exactly its own symbol.
    """

    def __init__(self, inner, name: str, symbols: list[str] | None = None) -> None:
        self._inner = inner
        self.name = name
        self.symbols: list[str] = [s.upper().replace("/", "") for s in (symbols or [])]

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


def _roster_entry_v2config(cid: str, symbol: str, params: dict | None):
    """Card f1f5dbad: the SINGLE V2Config builder for every strategy this
    runner constructs (legacy staged cluster and roster path alike).

    Returns the symbol plus ``tp_rr`` taken from the entry's ``params``
    when present, else the V2Config default (1.0 — bit-identical to the
    pre-card geometry). A present ``tp_rr`` that is not a finite number
    > 0 makes the builder return None; the caller SKIPS the entry with
    one log line (candidate_id, field, value) BEFORE any order is
    placed — never ``_fatal`` (skip-and-continue, card requirement).
    """
    import math

    from forex_bot.factory.templates.strategies_v2 import V2Config

    if not isinstance(params, dict) or "tp_rr" not in params:
        return V2Config(symbol=symbol)
    raw = params["tp_rr"]
    # strict type check (rework r1, Rin HIGH): present values are accepted
    # only as non-bool int/float, finite and > 0 — no float(str) coercion,
    # no try/except acceptance path.
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or not math.isfinite(raw)
        or raw <= 0
    ):
        logger.error(
            "roster entry %s: params.tp_rr invalid value %r — SKIPPED "
            "(must be a finite number > 0)", cid, raw,
        )
        return None
    return V2Config(symbol=symbol, tp_rr=raw)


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
            strat = KillzoneAdxConfluenceStrategy(
                _roster_entry_v2config(cid, SYMBOL, {}), adx_threshold=thr
            )
        elif cid.startswith("dc-rsi-"):
            period = int(cid.rsplit("dc", 1)[-1])
            strat = DonchianRsiRegimeStrategy(
                _roster_entry_v2config(cid, SYMBOL, {}), donchian_period=period
            )
        elif cid.startswith("sq-vol-"):
            floor = float(cid.rsplit("mfl", 1)[-1])
            strat = SqueezeVolumeConfluenceStrategy(
                _roster_entry_v2config(cid, SYMBOL, {}), mfi_floor=floor
            )
        else:
            logger.error("unknown staged family for %s — SKIPPED", cid)
            continue
        label = f"{cid} [demo-paper]"
        if label in seen_names:
            continue
        seen_names.add(label)
        # Card b761beaf C3-2: legacy staged candidates are all SYMBOL
        # (XAUUSD) — declare it explicitly so strict pairing pairs each
        # strategy to its own symbol only.
        strategies.append(_NamedStrategy(strat, label, symbols=[SYMBOL]))
        logger.info("staged: %s", label)
    return strategies


# ── Card 5f367c7c: demo-roster entry (lock gating + transport seam) ──────


def _canonical_root() -> Path:
    """Canonical checkout root (C1/CB1 anchor): AYUMI_BROKER_ROOT or REPO.

    The pid_guard session lock and the credential store anchor HERE — to the
    canonical root, not the running checkout — so duplicate-start refusal
    works across checkouts and credentials stay the single canonical store
    (RULE #2). The broker's own artifacts live in the same root (CB1).
    """
    # Empty-string guard (card b9756d79, rin r1 c95c4d22 delta): an env
    # var set to "" must not degrade to Path("") == cwd — that silently
    # reintroduces the cwd-anchored-store bug this anchor removes.
    override = os.environ.get("AYUMI_BROKER_ROOT", "").strip()
    return Path(override) if override else Path(REPO)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Wave-5 cTrader DEMO paper runner (REAL execution on DEMO)",
    )
    parser.add_argument(
        "--config", type=Path, default=DEFAULT_ROSTER_CONFIG,
        help="demo-roster config YAML (roster mode; ignored with --legacy)",
    )
    parser.add_argument(
        "--transport", choices=("auto", "broker", "direct"), default="auto",
        help="transport seam override; 'auto' = config value "
             "(direct until the CB1 cutover, broker at/after it)",
    )
    parser.add_argument(
        "--legacy", action="store_true",
        help="legacy staged-config mode (XAUUSD M15 killzone-mom "
             "paper_ftmo_1step*.yaml) — the pre-card behavior",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="wire strategies, print the plan, exit 0 — no engine start",
    )
    return parser.parse_args(argv)


def _fatal(message: str) -> None:
    """Fail-closed exit 2 (human-required class — systemd does NOT restart)."""
    print(f"FATAL: {message}", flush=True)
    raise SystemExit(2)


def _load_symbol_lot_sizes(path: Path | None = None) -> dict[str, int] | None:
    """Load per-symbol lot sizes (units per 1.0 lot) → ForwardTestConfig.

    Card 0b27abc1 r3: wire volume = lots × lotSize (10^5 FX majors,
    100 XAUUSD, 5_000 XAGUSD — ground truth: live fills 2026-11-20
    09:25-09:30Z). A missing/unreadable/unparsable config is a WARNING,
    never a crash: the roster runs with the 100_000 FX default and the
    per-symbol default log in BrokerSpotFeed stays loud.
    """
    path = path or DEFAULT_SYMBOL_LOT_SIZES
    try:
        raw = path.read_text()
    except FileNotFoundError:
        logger.warning(
            "symbol-lot-sizes.yaml missing at %s — engine uses the "
            "100_000 FX default per symbol (card 0b27abc1)", path,
        )
        return None
    except OSError as exc:
        logger.warning(
            "symbol-lot-sizes.yaml unreadable at %s (%s) — defaults in use",
            path, exc,
        )
        return None
    import yaml

    try:
        data = yaml.safe_load(raw)
    except Exception as exc:  # noqa: BLE001 — config must never kill the roster
        logger.warning(
            "symbol-lot-sizes.yaml unparsable at %s (%s) — defaults in use",
            path, exc,
        )
        return None
    if not isinstance(data, dict):
        logger.warning(
            "symbol-lot-sizes.yaml at %s is not a mapping — defaults in use",
            path,
        )
        return None
    sizes: dict[str, int] = {}
    for name, value in data.items():
        try:
            sizes[str(name).strip().upper().replace("/", "")] = int(value)
        except (TypeError, ValueError):
            logger.warning(
                "symbol-lot-sizes: skipping unparsable entry %r=%r",
                name, value,
            )
    return sizes or None


def _load_roster_config(path: Path) -> dict:
    """Load + validate the demo-roster config (fail closed on anything off)."""
    import yaml

    if not path.exists():
        _fatal(f"roster config missing: {path}")
    cfg = yaml.safe_load(path.read_text()) or {}
    if cfg.get("schema") != "demo_roster_v1":
        _fatal(f"roster config {path}: schema must be demo_roster_v1, "
               f"got {cfg.get('schema')!r}")
    # AC5 defense in depth: the host is NOT config-overridable. Anything
    # other than the pinned DEMO host fails closed before any connection.
    host = cfg.get("openapi_host")
    if host is not None and str(host) != DEMO_HOST:
        _fatal(f"roster config pins non-demo host {host!r} — live host "
               "refused (fail closed on non-demo)")
    return cfg


def _resolve_transport(flag: str, cfg: dict) -> str:
    """Transport seam (RULE #1 re-scope, owner comment 2026-11-17T15:36Z).

    - flag ``broker``/``direct`` overrides the config ``transport`` value;
      ``auto`` means "use the config value" (direct until the owner flips it
      at the CB1 cutover window).
    - broker selected → capability check (CB3 glue, card b9f08e6f): the
      engine's BrokerSpotFeed glue must be importable; if it is genuinely
      missing this still fails LOUD exit 2 — no silent direct fallback.
      Broker selection also FORBIDS a direct-connect path: once the broker
      owns the session, no consumer opens its own.
    - direct selected while the broker session exists (explicit socket
      config, AYUMI_CTRADER_BROKER_SOCKET, or a live socket file) → loud
      exit 2: once the broker owns the session, no consumer retains a
      direct-connect path.
    """
    transport = flag if flag != "auto" else str(cfg.get("transport") or "direct").strip().lower()
    socket_cfg = str(cfg.get("broker_socket") or "").strip()
    socket_env = os.environ.get(BROKER_SOCKET_ENV, "").strip()
    socket_path = Path(socket_env) if socket_env else default_socket_path()

    if transport == "broker":
        # Capability check (card b9f08e6f): glue present → allow; missing
        # glue → loud exit 2, exactly as before. No silent fallback.
        try:
            from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed  # noqa: F401
            from ctrader_broker import BrokerFeedClient  # noqa: F401
        except ImportError as exc:
            _fatal(
                "transport=broker selected but the ForwardTestEngine broker-feed "
                f"glue is not available ({exc}; socket {socket_path}). "
                "Refusing to silently fall back to direct — install/fix the "
                "broker-glue card deliverables."
            )
        logger.info("transport=broker: broker-feed glue present — engine will "
                    "ride broker IPC (no direct cTrader session)")
        return transport
    if transport != "direct":
        _fatal(f"unknown transport {transport!r} (expected broker|direct)")

    if socket_cfg or socket_env or socket_path.exists():
        why = "explicitly configured" if (socket_cfg or socket_env) else "ACTIVE"
        _fatal(
            f"transport=direct forbidden post-cutover — broker session {why} "
            f"at {socket_path}. RULE #1: once the broker owns the session the "
            "runner rides broker IPC; no direct connection, no silent fallback."
        )
    return transport


def _build_strategies_roster(cfg: dict) -> tuple[list, list[str], int]:
    """Instantiate one live-engine strategy per enabled roster entry.

    Roster order IS the owner ruling (family diversification first, then
    costed PF) — preserved as-is from the roster cut. auto_enable_cap
    truncates the auto-enabled set (beyond-cap entries log the
    manual-approve path); an unknown family or param fails closed (2).
    """
    entries = cfg.get("strategies") or []
    if not entries:
        _fatal("roster config has no strategies")
    enabled = [e for e in entries if e.get("enabled")]
    if not enabled:
        _fatal("roster config has no enabled strategies")
    try:
        cap = int(cfg.get("auto_enable_cap", 10))
    except (TypeError, ValueError):
        _fatal(f"auto_enable_cap not an int: {cfg.get('auto_enable_cap')!r}")
    if cap < 1:
        _fatal(f"auto_enable_cap must be >= 1, got {cap}")

    deferred = enabled[cap:]
    run = enabled[:cap]
    if deferred:
        logger.warning(
            "auto-enable cap=%d: %d roster entries deferred (manual-approve "
            "path): %s", cap, len(deferred),
            ", ".join(str(e.get("candidate_id")) for e in deferred),
        )

    sys.path.insert(0, str(REPO / "src"))
    from forex_bot.factory.templates.strategies_confluence import (
        DonchianRsiRegimeStrategy,
        KillzoneAdxConfluenceStrategy,
    )
    from forex_bot.factory.templates.strategies_htf import (
        DonchianRsiHtfAlignedStrategy,
    )

    bar_minutes = int(cfg.get("bar_period_minutes", 5))
    strategies: list = []
    seen_names: set[str] = set()
    symbols: list[str] = []
    strategy_timeframes: dict[str, int] = {}
    # Engine whitelist (ForwardTestEngine._ALLOWED_TIMEFRAMES).
    allowed_tf = {5, 15, 60, 240}
    for entry in run:
        cid = str(entry.get("candidate_id") or "")
        family = str(entry.get("family") or "")
        symbol = str(entry.get("symbol") or "").upper()
        tf = str(entry.get("tf") or "").upper()
        params = entry.get("params") or {}
        if not cid or not symbol:
            _fatal(f"roster entry missing candidate_id/symbol: {entry!r}")
        # Card f1f5dbad: validate the entry's tp_rr (via the single V2Config
        # builder) BEFORE the family dispatch — an invalid tp_rr skips the
        # entry (one log line) before any order can be placed.
        cfg_v2 = _roster_entry_v2config(cid, symbol, params)
        if cfg_v2 is None:
            continue
        # Base engine bar period stays M{bar_minutes} for every entry; an
        # entry may run on a DIFFERENT whitelisted timeframe via the engine's
        # per-strategy timeframe map (card 2079fe09: M15 HTF-alignment
        # qualifiers ride their own M15 trendbars while the engine stays M5).
        entry_tf_minutes = int(tf[1:]) if tf.startswith("M") and tf[1:].isdigit() else None
        if entry_tf_minutes not in allowed_tf:
            _fatal(f"roster entry {cid}: tf {tf!r} not whitelisted {sorted(allowed_tf)} — fail closed")
        if entry_tf_minutes == bar_minutes:
            pass  # rides the base engine bars
        elif bar_minutes in (5, 15) and entry_tf_minutes in (5, 15):
            pass  # M5 base + M15 entry (or M15 base + M5 entry) — per-strategy feed
        else:
            _fatal(f"roster entry {cid}: tf {tf!r} incompatible with bar period M{bar_minutes} — fail closed")
        if family in ("killzone_adx_grid_v5", "kz-adx"):
            try:
                threshold = float(params["adx_threshold"])
            except (KeyError, TypeError, ValueError):
                _fatal(f"roster entry {cid}: kz-adx requires numeric "
                       f"params.adx_threshold, got {params!r}")
            strat = KillzoneAdxConfluenceStrategy(
                cfg_v2, adx_threshold=threshold
            )
        elif family in ("donchian_rsi_grid_v5", "dc-rsi"):
            try:
                period = int(params["donchian_period"])
            except (KeyError, TypeError, ValueError):
                _fatal(f"roster entry {cid}: dc-rsi requires int "
                       f"params.donchian_period, got {params!r}")
            strat = DonchianRsiRegimeStrategy(
                cfg_v2, donchian_period=period
            )
        elif family in ("donchian_rsi_htf_grid_v7", "dc-rsi-htf"):
            try:
                period = int(params["donchian_period"])
                htf_period = int(params["htf_ema_period"])
            except (KeyError, TypeError, ValueError):
                _fatal(f"roster entry {cid}: dc-rsi-htf requires int "
                       f"params.donchian_period + params.htf_ema_period, got {params!r}")
            strat = DonchianRsiHtfAlignedStrategy(
                cfg_v2, donchian_period=period,
                htf_ema_period=htf_period,
            )
        else:
            _fatal(f"roster entry {cid}: unknown family {family!r} — fail closed")
        label = f"{cid} [demo-roster]"
        if label in seen_names:
            logger.error("duplicate roster label %s — SKIPPED", label)
            continue
        seen_names.add(label)
        # Card b761beaf C3-2: each roster entry declares its own symbol so
        # strict pairing (cTraderLiveAdapter AC3-1) never mispairs a
        # single-symbol grid strategy onto another feed symbol.
        strategies.append(_NamedStrategy(strat, label, symbols=[symbol]))
        if entry_tf_minutes != bar_minutes:
            strategy_timeframes[label] = entry_tf_minutes
        # Card a41fe19f: carry the family on the wrapper; the LAUNCHER
        # builds strategy_families[label] = family for EVERY entry (the
        # builder's return shape is frozen by regression tests).
        strategies[-1].family = family
        if symbol not in symbols:
            symbols.append(symbol)
        logger.info("staged: %s", label)
    if not strategies:
        _fatal("no roster strategies built")
    return strategies, symbols, bar_minutes, strategy_timeframes or None


# Card 6f233b97: exit-code contract (as-code mirror of the contract in both
# roster unit headers, card 5f367c7c). systemd Restart=on-failure only fires
# on the codes this table marks auto-restart.
EXIT_RESTART_INTENDED_SELF_STOP = 3
"""Exit code for a restart-intended engine self-stop (rotation / reconnect
breaker) after a completed bounded teardown.

Exit-code contract (unit headers, card 5f367c7c):

====  ===========================================
0     clean stop (operator SIGINT/SIGTERM wins)
1     duplicate-start lock
2     human-required (creds/config/transport)
3     restart-intended self-stop (THIS constant)
other unexpected = auto-restart
====  ===========================================

The runner uses 3, not 1 or 2, because slot B's unit sets
``RestartPreventExitStatus='1 2'`` — exits 1 and 2 never restart there, and
both roster units are Restart=on-failure, so exit 0 strands them (the
2026-12-08 38h wedge, incident card 98c36e1d).
"""


_ENGINE_STOP_BUDGET_S = 90.0


def _stop_engine_bounded(
    engine: ForwardTestEngine,
    timeout_s: float = _ENGINE_STOP_BUDGET_S,
) -> None:
    """Card 5e9afde7 (b): bounded, fail-closed engine teardown.

    ``engine.stop()`` joins the health-monitor thread and tears down feed
    and collector threads; when the broker IPC peer is dead those paths can
    block — exactly how the roster wedged silently after 'requesting clean
    stop' (2026-12-06 00:44Z: PID alive, zero log lines for ~4h). If the
    stop does not complete within the budget, fail CLOSED: log CRITICAL
    and hard-exit so systemd restarts the unit — a lost teardown beats a
    wedged live roster.
    """
    done = threading.Event()

    def _run() -> None:
        try:
            engine.stop()
        except Exception:  # noqa: BLE001 — logged; the budget judge decides
            logger.exception("engine.stop() raised during teardown")
        finally:
            done.set()

    worker = threading.Thread(target=_run, name="engine-stop", daemon=True)
    worker.start()
    if not done.wait(timeout_s):
        logger.critical(
            "engine.stop() incomplete after %.0fs (broker IPC dead?) — "
            "failing closed: hard-exit 3 so systemd restarts the roster",
            timeout_s,
        )
        os._exit(3)
    worker.join(timeout=5.0)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _parse_args(list(argv) if argv is not None else sys.argv[1:])
    # ADR-1 entry gating (card A1 re-scope): the session lock is acquired
    # BEFORE any credential/transport work — a duplicate start is refused
    # (exit 1) before it can touch anything. The lock anchors to the
    # canonical root so refusals also cover cross-checkout duplicates, and
    # it is PER ACCOUNT: the roster config is loaded first (read-only YAML,
    # no credential/transport work) to derive data/
    # wave5_demo_paper_<account_id>.pid, so a second different-account
    # instance is allowed at the lock level while a SAME-account duplicate
    # is still refused. Legacy mode keeps the historical fixed path.
    if args.legacy:
        lock_path = _canonical_root() / DEMO_ROSTER_LOCK
    else:
        account_id = _account_id_from_config(_load_roster_config(args.config))
        lock_path = demo_roster_lock_path(_canonical_root(), account_id)
        logger.info("per-account session lock: %s (ADR-1: one runner per account)",
                    lock_path)
    # Card f0bc9db9: operator escape hatch — AYUMI_ROSTER_LOCK overrides the
    # derived/legacy path (relative paths anchor at the canonical root, like
    # DEMO_ROSTER_LOCK). Logged loudly so a mis-set env is visible in units.
    env_lock = os.environ.get("AYUMI_ROSTER_LOCK", "").strip()
    if env_lock:
        _env_path = Path(env_lock)
        if not _env_path.is_absolute():
            _env_path = _canonical_root() / _env_path
        lock_path = _env_path
        logger.info("session lock overridden by AYUMI_ROSTER_LOCK: %s", lock_path)
    with acquire_pid_lock(lock_path) as guard:
        guard.write_pid()
        return _run(args)


def _stop_summary_line(engine: Any) -> str:
    """Stop-line payload sourced ONLY from actually tracked paper-trader
    stats (card eec90a23 AC2): real balance/trades/pnl when the engine
    tracked fills, or an explicit not-tracked marker when it never did
    (pre-ledger path / paper trader absent). Never a fabricated zeros
    row presented as ground truth. Keeps the ``Forward test stopped:``
    prefix consumed by downstream log scrapers.
    """
    trader = getattr(engine, "_paper_trader", None)
    stats = None
    if trader is not None:
        try:
            stats = trader.get_stats()
        except Exception as exc:  # honest degrade — never invent numbers
            logger.warning("paper-trader stats unavailable at stop: %s: %s",
                           type(exc).__name__, exc)
            stats = None
    if stats is None:
        return ("Forward test stopped: fills/PnL not tracked"
                " (no paper-trader stats available)")
    return (
        "Forward test stopped: balance=%.2f trades=%d pnl=%.2f"
        % (
            stats.current_balance,
            stats.trades_executed,
            stats.current_balance - stats.starting_balance,
        )
    )


def _run(args: argparse.Namespace) -> int:
    dry_run = args.dry_run
    root = _canonical_root()

    cred_mgr = CredentialManager(
        credentials_path=root / "data" / ".credentials",
        env_path=root / ".env",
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

    if args.legacy:
        strategies = _build_strategies()
        symbols = [SYMBOL]
        bar_minutes = BAR_PERIOD_MINUTES
        starting_balance = 10_000.0
        transport = "direct"  # legacy staged path predates the broker seam
        roster_cfg = {}
        strategy_timeframes = None
        strategy_families = {}  # card a41fe19f: no roster family map on the legacy path
    else:
        roster_cfg = _load_roster_config(args.config)
        transport = _resolve_transport(args.transport, roster_cfg)
        strategies, symbols, bar_minutes, strategy_timeframes = (
            _build_strategies_roster(roster_cfg)
        )
        starting_balance = float(roster_cfg.get("starting_balance", 10_000.0))
        # Card a41fe19f: family map for EVERY roster entry (launcher-built,
        # same labels as strategy_timeframes; getattr keeps stubbed
        # strategies in regression tests working).
        strategy_families = {
            (getattr(s, "name", None) or str(s)): str(getattr(s, "family", "") or "")
            for s in strategies
        }
    if not strategies:
        print("FATAL: no enabled staged candidates", flush=True)
        return 2

    # Card d3bf8456 (Ava council 2026-12-03 22:42Z): an enforcing roster
    # MUST declare an ABSOLUTE per-roster kill-switch state dir — a
    # relative/missing dir would fall back to the shared default and let
    # two rosters cross-kill via one global.state. Fail-loud at startup.
    _ks_enforce = False
    _ks_state_dir = None
    if args.config:
        _ks_enforce = bool(roster_cfg.get("kill_switch_enforce", False))
        _ks_state_dir = str(roster_cfg.get("kill_switch_state_dir") or "").strip() or None
    if _ks_enforce and (not _ks_state_dir or not os.path.isabs(_ks_state_dir)):
        print(
            "FATAL: kill_switch_enforce=true requires an ABSOLUTE "
            "kill_switch_state_dir in the roster yaml (got: "
            f"{_ks_state_dir!r}) — relative dirs risk two rosters sharing "
            "global.state (card d3bf8456)",
            flush=True,
        )
        return 2

    config = ForwardTestConfig(
        symbol=symbols[0],
        symbols=symbols,
        starting_balance=starting_balance,  # FTMO 1-Step baseline
        min_confidence=0.50,
        bar_period_minutes=bar_minutes,
        min_bars_for_evaluation=50,
        max_bars_per_symbol=500,
        live_mode=True,  # DEMO execution via demo.ctraderapi.com (host below)
        openapi_host=DEMO_HOST,
        openapi_port=DEMO_PORT,
        broker_feed=(transport == "broker"),  # CB3: engine rides broker IPC
        broker_socket=str(roster_cfg.get("broker_socket") or "") or None,
        # Card 0b27abc1 r3: per-symbol wire volume scale (10^5 FX, 100
        # XAUUSD); None → BrokerSpotFeed's loud 100_000 defaults.
        symbol_lot_sizes=_load_symbol_lot_sizes(),
        strategy_timeframes=dict(strategy_timeframes) if strategy_timeframes else None,
        # Card a41fe19f: stale-order hourly check flag + mode, plus the
        # roster family map (label -> family) for the signal check.
        stale_order_check_enabled=bool(
            (roster_cfg.get("stale_order_check") or {}).get("enabled", False)
        ),
        stale_order_check_mode=str(
            (roster_cfg.get("stale_order_check") or {}).get("mode", "dry")
        ),
        strategy_families=dict(strategy_families) if strategy_families else None,
        # Card 4ae2b460: the roster yaml's `account:` (or `account_id:`)
        # must reach the engine — otherwise ForwardTestConfig.account stays
        # None and the broker feed subscribes + routes to the broker
        # DEFAULT (= primary). Raw string (numeric id or ACCT_SLOT_*
        # alias); the engine's _resolve_broker_account_id() resolves slot
        # aliases fail-closed. Env AYUMI_ROSTER_ACCOUNT stays as the
        # engine-side fallback for deployments that set only the unit env.
        account=str(roster_cfg.get("account")
                    or roster_cfg.get("account_id") or "").strip() or None,
        # Card 42c968e7 arm (owner GO 2026-12-01): optional per-cell ladder
        # enable from the roster yaml — ladder_variant selects the registered
        # variant (L1/L2); optional ladder_rungs/ladder_far_tp_r override the
        # variant's rungs/tail (validated fail-loud in the engine).
        ladder_variant=str(roster_cfg.get("ladder_variant") or "").strip() or None,
        # Card d3bf8456 (owner ruling 2026-12-03): per-roster kill switch
        # arming, default false = current behavior. Enforcing rosters MUST
        # carry an ABSOLUTE per-roster state dir (fail-loud below) so two
        # rosters cannot share global.state and cross-kill.
        kill_switch_enforce=bool(roster_cfg.get("kill_switch_enforce", False)),
        # Card eb92edda: late-fill SL/TP attach switch from the roster yaml
        # (default false = today's behavior). true = a late fill attaches
        # the signal's SL/TP through the engine's amend branch; on attach
        # failure the deferred server-truth SL verify still runs.
        late_fill_attach_sl_tp=bool(roster_cfg.get("late_fill_attach_sl_tp", False)),
        kill_switch_state_dir=(
            str(roster_cfg.get("kill_switch_state_dir") or "").strip() or None
        ),
        ladder_rungs=roster_cfg.get("ladder_rungs") or None,
        ladder_far_tp_r=(
            float(roster_cfg["ladder_far_tp_r"])
            if roster_cfg.get("ladder_far_tp_r") is not None else None
        ),
        log_dir="logs/wave5_demo_paper",
        health_monitor_interval_sec=5.0,
        max_reconnect_attempts=20,
        reset_on_start=False,
    )
    ftmo = FTMOConfig(
        daily_loss_limit_pct=0.03,      # FTMO 1-Step Standard 3% daily
        total_drawdown_limit_pct=0.10,  # FTMO 10% total
        max_trades_per_day=4,
        max_positions=2,
        min_risk_reward=0.0,
    )

    if dry_run:
        print(f"DRY-RUN OK: {len(strategies)} strategies wired for DEMO ({DEMO_HOST}):")
        print(f"  symbols={symbols} bar_period=M{bar_minutes}")
        for s in strategies:
            print(f"  {s.name}")
        return 0

    engine = ForwardTestEngine(config=config, strategies=strategies, ftmo_config=ftmo)
    # Card 79b6a92a: the emission hooks getattr-guard `_blend_runner` —
    # without THIS attachment the B1a layer never runs in live. Must run
    # BEFORE engine.start() (the startup preflight reconciles open broker
    # positions into the runner's sizer when attached).
    attach_live_blend_runner(engine, config, ftmo)
    stop = threading.Event()

    def _sigint(_a, _b):
        stop.set()

    sig.signal(sig.SIGINT, _sigint)
    sig.signal(sig.SIGTERM, _sigint)

    if not engine.start():
        # Fail-closed (card c95c4d22): engine.start() returning False means
        # startup failed (e.g. credential gate). Exiting non-zero prevents
        # the zombie-idle state where the unit stays active doing nothing.
        logger.error("engine failed to start — exiting non-zero (fail-closed)")
        return 2
    logger.info("wave-5 DEMO paper engine running: %s strategies, symbols=%s, bar=M%d, host=%s",
                len(strategies), symbols, bar_minutes, DEMO_HOST)
    try:
        self_stopped = False
        while not stop.is_set():
            stop.wait(5)
            if not engine.is_running:
                # Card 5e9afde7 (b) + 6f233b97: the engine stopped ITSELF —
                # proactive 24h rotation (forward_test_engine.py L6042) or
                # the reconnect circuit-breaker (L6402). Exit NOW with exit
                # code 3 (restart-intended self-stop) so systemd's
                # Restart=on-failure actually restarts the unit with a fresh
                # session. Exit 0 here stranded both roster units for 38h
                # (2026-12-08, incident card 98c36e1d).
                self_stopped = True
                logger.info(
                    "engine self-stopped (rotation/circuit-breaker) — "
                    "exiting with status %d for systemd auto-restart "
                    "(restart-intended self-stop)",
                    EXIT_RESTART_INTENDED_SELF_STOP,
                )
                break
    finally:
        _stop_engine_bounded(engine)
        logger.info("%s", _stop_summary_line(engine))
        logger.info("engine stopped")
    # Card 6f233b97 AC (g): operator stop wins. If SIGINT/SIGTERM was
    # delivered — including during the teardown above — the human asked the
    # unit DOWN, so it stays down with exit 0 even when the engine also
    # self-stopped. Kill switch is unaffected by design (AC d): its trip
    # paths (ftmo_guard, position_monitor, open_api_spot_feed) flip
    # order-blocking state only and never set engine._running=False, so the
    # loop stays alive and this runner neither exits nor restarts on a kill
    # switch trip.
    if stop.is_set():
        return 0
    if self_stopped:
        return EXIT_RESTART_INTENDED_SELF_STOP
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
